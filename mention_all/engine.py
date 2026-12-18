"""
Core Asynchronous Mention-All Execution Engine for MANAGER Telegram Bot.
Uses MTProto for participant streaming and clickable emoji-based mentions,
with per-group isolation, instant cancellation, rate limiting, and FloodWait compliance.
"""

from __future__ import annotations

import asyncio
import html
import logging
import os
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Set, Tuple

from telethon import errors, types
from telethon.extensions import html as tl_html

from .mtproto_client import MTProtoBotClient, redact_secrets

logger = logging.getLogger("Manager.MentionAll")

RANDOM_EMOJI_MODE = "random"
DEFAULT_MENTION_EMOJI = RANDOM_EMOJI_MODE
RANDOM_MENTION_EMOJI_POOL: Tuple[str, ...] = (
    "👊", "🔔", "📢", "🔥", "⚡", "👋", "🎯", "🚨",
    "💥", "✨", "🚀", "👀", "🌟", "📌", "🎉", "🛡️",
)
MENTION_BATCH_SIZE = 10
DEFAULT_BATCH_INTERVAL_SEC = 2.5  # Strict 2-3s interval between batches

RE_SLASH_ALL = re.compile(r"^\s*/all(?:@([A-Za-z0-9_]+))?(?:[ \t]*\r?\n|[ \t]+|$)", re.IGNORECASE)
RE_AT_ALL = re.compile(r"^\s*@all(?:@([A-Za-z0-9_]+))?(?:[ \t]*\r?\n|[ \t]+|$)", re.IGNORECASE)
RE_URL_PRESENT = re.compile(r"https?://\S+|t\.me/\S+|telegram\.me/\S+", re.IGNORECASE)


def utf16_len(text: str) -> int:
    """Computes exact Telegram UTF-16 code-unit length for entity offsets and lengths."""
    if not text:
        return 0
    return len(text.encode("utf-16-le")) // 2


def validate_mention_emoji(raw: str) -> Optional[str]:
    """
    Validates a custom mention emoji string or the special 'random' mode.
    Rejects empty strings, whitespace/newlines, command prefixes, or overly long text.
    """
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    if cleaned.lower() == RANDOM_EMOJI_MODE:
        return RANDOM_EMOJI_MODE
    if any(ch.isspace() for ch in cleaned):
        return None
    if cleaned.startswith(("/", "@", "http://", "https://")):
        return None
    # Allow single emojis including skin tones / ZWJ sequences (typically <= 16 chars)
    if len(cleaned) > 16:
        return None
    return cleaned


def convert_aiogram_entities_to_telethon(
    entities: Optional[Sequence[Any]],
    cut_utf16: int = 0,
    max_utf16: Optional[int] = None,
) -> List[Any]:
    """
    Converts aiogram MessageEntity objects into Telethon TL MessageEntity instances,
    shifting offsets by cut_utf16 after stripping the command prefix.
    """
    if not entities:
        return []

    tl_entities: List[Any] = []
    for ent in entities:
        etype = getattr(ent, "type", None)
        if hasattr(etype, "value"):
            etype = etype.value

        raw_off = int(getattr(ent, "offset", 0))
        raw_len = int(getattr(ent, "length", 0))
        if raw_len <= 0:
            continue

        # Skip or clamp entities overlapping the removed command prefix
        end_pos = raw_off + raw_len
        if end_pos <= cut_utf16:
            continue
        if raw_off < cut_utf16:
            new_off = 0
            new_len = end_pos - cut_utf16
        else:
            new_off = raw_off - cut_utf16
            new_len = raw_len

        if max_utf16 is not None:
            if new_off >= max_utf16:
                continue
            new_len = min(new_len, max_utf16 - new_off)
        if new_len <= 0:
            continue

        tl_ent = None
        if etype == "bold":
            tl_ent = types.MessageEntityBold(offset=new_off, length=new_len)
        elif etype == "italic":
            tl_ent = types.MessageEntityItalic(offset=new_off, length=new_len)
        elif etype == "underline":
            tl_ent = types.MessageEntityUnderline(offset=new_off, length=new_len)
        elif etype == "strikethrough":
            tl_ent = types.MessageEntityStrike(offset=new_off, length=new_len)
        elif etype == "spoiler":
            tl_ent = types.MessageEntitySpoiler(offset=new_off, length=new_len)
        elif etype == "code":
            tl_ent = types.MessageEntityCode(offset=new_off, length=new_len)
        elif etype == "pre":
            tl_ent = types.MessageEntityPre(
                offset=new_off,
                length=new_len,
                language=getattr(ent, "language", None) or "",
            )
        elif etype == "text_link" and getattr(ent, "url", None):
            tl_ent = types.MessageEntityTextUrl(offset=new_off, length=new_len, url=str(ent.url))
        elif etype == "url":
            tl_ent = types.MessageEntityUrl(offset=new_off, length=new_len)
        elif etype == "mention":
            tl_ent = types.MessageEntityMention(offset=new_off, length=new_len)
        elif etype == "hashtag":
            tl_ent = types.MessageEntityHashtag(offset=new_off, length=new_len)
        elif etype == "cashtag":
            tl_ent = types.MessageEntityCashtag(offset=new_off, length=new_len)
        elif etype == "email":
            tl_ent = types.MessageEntityEmail(offset=new_off, length=new_len)
        elif etype == "phone_number":
            tl_ent = types.MessageEntityPhone(offset=new_off, length=new_len)
        elif etype == "blockquote":
            tl_ent = types.MessageEntityBlockquote(
                offset=new_off,
                length=new_len,
                collapsed=bool(getattr(ent, "collapsed", False)),
            )
        elif etype == "custom_emoji" and getattr(ent, "custom_emoji_id", None):
            try:
                tl_ent = types.MessageEntityCustomEmoji(
                    offset=new_off,
                    length=new_len,
                    document_id=int(ent.custom_emoji_id),
                )
            except (ValueError, TypeError):
                tl_ent = None
        elif etype == "text_mention" and getattr(ent, "user", None):
            u = ent.user
            tl_ent = types.MessageEntityTextUrl(
                offset=new_off,
                length=new_len,
                url=f"tg://user?id={u.id}",
            )

        if tl_ent is not None:
            tl_entities.append(tl_ent)

    return tl_entities


def extract_trigger_and_announcement(
    raw_text: str,
    entities: Optional[Sequence[Any]] = None,
    trigger_kind: str = "auto",
    bot_username: Optional[str] = None,
) -> Tuple[bool, str, List[Any]]:
    """
    Parses /all or @all trigger messages, returning (matched, announcement_text, shifted_tl_entities).
    Never leaves /all or @all command prefixes at the top of the announcement.
    Preserves multiline content, line breaks, links, and Telegram formatting entities.
    """
    if not raw_text:
        return False, "", []

    match = None
    if trigger_kind in ("slash", "auto"):
        match = RE_SLASH_ALL.match(raw_text)
    if match is None and trigger_kind in ("at", "auto"):
        match = RE_AT_ALL.match(raw_text)
    if match is None:
        return False, "", []

    mentioned_bot = match.group(1)
    if mentioned_bot and bot_username:
        if mentioned_bot.lower() != bot_username.lower():
            return False, "", []

    cut_idx = match.end()
    announcement = raw_text[cut_idx:]
    # Trim trailing whitespace/newlines only, preserving intentional internal line breaks
    announcement = announcement.rstrip()

    cut_u16 = utf16_len(raw_text[:cut_idx])
    max_u16 = utf16_len(announcement)
    tl_entities = convert_aiogram_entities_to_telethon(entities, cut_utf16=cut_u16, max_utf16=max_u16)
    return True, announcement, tl_entities


def parse_html_for_telethon(raw_text: str) -> Tuple[str, List[Any]]:
    """
    Parses optional Telegram HTML formatting into plain text + Telethon entities
    for DM-composed and scheduled announcements. Falls back safely to plain text.
    """
    if not raw_text:
        return "", []
    cleaned = raw_text.strip()
    if "<" in cleaned and ">" in cleaned:
        try:
            parsed_text, parsed_entities = tl_html.parse(cleaned)
            return parsed_text, list(parsed_entities or [])
        except Exception:
            pass
    return cleaned, []


@dataclass(slots=True)
class MentionMemberTarget:
    user_id: int
    access_hash: int = 0
    first_name: str = "User"
    username: Optional[str] = None


def build_batch_message(
    announcement_text: str,
    announcement_entities: Optional[Sequence[Any]],
    members: Sequence[MentionMemberTarget],
    mention_emoji: str = DEFAULT_MENTION_EMOJI,
    force_text_url_fallback: bool = False,
) -> Tuple[str, List[Any]]:
    """
    Constructs a single Mention-All batch message containing:
    - Optional announcement text (links, multiline, formatting preserved)
    - Space-separated clickable emoji mentions (no visible names, usernames, IDs, or batch headers)
    """
    emoji = validate_mention_emoji(mention_emoji) or DEFAULT_MENTION_EMOJI
    if emoji == RANDOM_EMOJI_MODE:
        per_member_emojis = [random.choice(RANDOM_MENTION_EMOJI_POOL) for _ in members]
    else:
        per_member_emojis = [emoji for _ in members]

    space_u16 = utf16_len(" ")
    emoji_line = " ".join(per_member_emojis)
    ann = (announcement_text or "").rstrip()

    # Telegram message max length guard (4096 chars)
    max_msg_chars = 4096
    sep = "\n\n" if ann and emoji_line else ""
    allowed_ann_chars = max_msg_chars - len(sep) - len(emoji_line)
    if ann and allowed_ann_chars < len(ann):
        if allowed_ann_chars > 3:
            ann = ann[: allowed_ann_chars - 3].rstrip() + "..."
        else:
            ann = ""
            sep = ""

    ann_u16 = utf16_len(ann)
    clipped_entities = []
    for ent in (announcement_entities or []):
        off = getattr(ent, "offset", 0)
        ln = getattr(ent, "length", 0)
        if off < ann_u16 and ln > 0:
            if off + ln > ann_u16:
                try:
                    ent_copy = type(ent)(**{k: v for k, v in ent.__dict__.items()})
                    ent_copy.length = ann_u16 - off
                    clipped_entities.append(ent_copy)
                except Exception:
                    pass
            else:
                clipped_entities.append(ent)

    if ann:
        full_text = f"{ann}{sep}{emoji_line}"
        cur_off = utf16_len(ann + sep)
    else:
        full_text = emoji_line
        cur_off = 0

    all_entities: List[Any] = list(clipped_entities)
    for member, mem_emoji in zip(members, per_member_emojis):
        mem_u16 = utf16_len(mem_emoji)
        if not force_text_url_fallback and member.access_hash:
            all_entities.append(
                types.InputMessageEntityMentionName(
                    offset=cur_off,
                    length=mem_u16,
                    user_id=types.InputUser(user_id=member.user_id, access_hash=member.access_hash),
                )
            )
        else:
            all_entities.append(
                types.MessageEntityTextUrl(
                    offset=cur_off,
                    length=mem_u16,
                    url=f"tg://user?id={member.user_id}",
                )
            )
        cur_off += mem_u16 + space_u16

    return full_text, all_entities


@dataclass
class MentionOperationState:
    chat_id: int
    chat_title: str = "Group"
    initiator_id: int = 0
    status: str = "idle"  # idle, running, waiting_flood, completed, cancelled, failed
    eligible_count: int = 0
    mentioned_count: int = 0
    reported_total: Optional[int] = None
    remaining_estimate: Optional[int] = None
    batches_completed: int = 0
    partial_access: bool = False
    partial_reason: str = ""
    error_message: str = ""
    started_at: float = 0.0
    finished_at: Optional[float] = None
    task: Optional[asyncio.Task] = field(default=None, repr=False)
    is_scheduled: bool = False
    link_preview: bool = True
    mention_emoji: str = DEFAULT_MENTION_EMOJI

    @property
    def is_active(self) -> bool:
        return (
            self.status in ("running", "waiting_flood")
            and self.task is not None
            and not self.task.done()
        )


class MentionAllManager:
    """
    Coordinates per-group Mention-All execution, global concurrency limits,
    per-group cooldowns, instant async cancellation, and DM status reporting.
    """

    def __init__(
        self,
        mtproto: MTProtoBotClient,
        settings_provider: Callable[[int], Dict[str, Any]],
        aiogram_bot_provider: Callable[[], Any],
        title_resolver: Optional[Callable[[int], Awaitable[str]]] = None,
        max_concurrent_groups: Optional[int] = None,
        batch_interval_sec: float = DEFAULT_BATCH_INTERVAL_SEC,
        batch_size: int = MENTION_BATCH_SIZE,
    ) -> None:
        self._mtproto = mtproto
        self._get_settings = settings_provider
        self._get_aiogram_bot = aiogram_bot_provider
        self._resolve_title = title_resolver

        env_conc = os.getenv("MENTION_MAX_CONCURRENT_GROUPS", "3").strip()
        try:
            conc = max_concurrent_groups if max_concurrent_groups is not None else max(1, int(env_conc))
        except (ValueError, TypeError):
            conc = 3
        self._max_concurrent_groups = max(1, conc)
        self._semaphore = asyncio.Semaphore(self._max_concurrent_groups)

        # Keep batch delay strictly within Telegram-friendly 2-3s range by default
        self._batch_interval_sec = max(0.0, float(batch_interval_sec))
        self._batch_size = max(1, int(batch_size))

        self._group_locks: Dict[int, asyncio.Lock] = {}
        self._states: Dict[int, MentionOperationState] = {}
        self._last_manual_trigger_ts: Dict[int, float] = {}

    def _get_group_lock(self, chat_id: int) -> asyncio.Lock:
        lock = self._group_locks.get(chat_id)
        if lock is None:
            if len(self._group_locks) > 2000:
                unlocked = [cid for cid, lk in list(self._group_locks.items()) if not lk.locked() and not self.is_running(cid)]
                for cid in unlocked[:1000]:
                    self._group_locks.pop(cid, None)
            lock = asyncio.Lock()
            self._group_locks[chat_id] = lock
        return lock

    def is_running(self, chat_id: int) -> bool:
        st = self._states.get(chat_id)
        return bool(st and st.is_active)

    def get_state(self, chat_id: int) -> Optional[MentionOperationState]:
        return self._states.get(chat_id)

    def get_cooldown_remaining(self, chat_id: int) -> int:
        s = self._get_settings(chat_id)
        cd = max(0, int(s.get("mention_cooldown_sec", 30)))
        if cd <= 0:
            return 0
        last_ts = self._last_manual_trigger_ts.get(chat_id, 0.0)
        elapsed = time.monotonic() - last_ts
        if elapsed < cd:
            return int(cd - elapsed) + 1
        return 0

    async def start_operation(
        self,
        chat_id: int,
        initiator_id: int,
        announcement_text: str = "",
        announcement_entities: Optional[Sequence[Any]] = None,
        reply_to_msg_id: Optional[int] = None,
        topic_thread_id: Optional[int] = None,
        chat_title: Optional[str] = None,
        bypass_cooldown: bool = False,
        is_scheduled: bool = False,
        override_emoji: Optional[str] = None,
        override_link_preview: Optional[bool] = None,
    ) -> Tuple[bool, str]:
        """
        Validates preconditions under a per-group async lock and starts an asynchronous
        Mention-All operation for chat_id. Returns (started, status_message).
        """
        lock = self._get_group_lock(chat_id)
        async with lock:
            s = self._get_settings(chat_id)

            if not s.get("mention_all_enabled", True):
                return False, "🛑 Mention-All is currently disabled in this group's settings (Emergency Disable active)."

            if self.is_running(chat_id):
                return False, "⏳ A Mention-All operation is already running in this group. Use /cancel to stop it first."

            if not bypass_cooldown and not is_scheduled:
                rem_cd = self.get_cooldown_remaining(chat_id)
                if rem_cd > 0:
                    return False, f"⏱️ Cooldown active. Please wait {rem_cd}s before triggering Mention-All again."

            if not await self._mtproto.ensure_connected():
                reason = self._mtproto.last_error or "MTProto client unavailable (check API_ID / API_HASH)."
                return False, f"❌ MTProto authentication not ready: {redact_secrets(reason)}"

            resolved_title = chat_title or "Group"
            if not chat_title and self._resolve_title:
                try:
                    resolved_title = await self._resolve_title(chat_id)
                except Exception:
                    resolved_title = "Group"

            emoji = validate_mention_emoji(override_emoji or s.get("mention_emoji", DEFAULT_MENTION_EMOJI)) or DEFAULT_MENTION_EMOJI
            link_preview = bool(s.get("mention_link_preview", True)) if override_link_preview is None else bool(override_link_preview)

            if not is_scheduled:
                self._last_manual_trigger_ts[chat_id] = time.monotonic()

            state = MentionOperationState(
                chat_id=chat_id,
                chat_title=resolved_title,
                initiator_id=initiator_id,
                status="running",
                started_at=time.time(),
                is_scheduled=is_scheduled,
                link_preview=link_preview,
                mention_emoji=emoji,
            )
            self._states[chat_id] = state

            target_reply_id = reply_to_msg_id if reply_to_msg_id else topic_thread_id
            state.task = asyncio.create_task(
                self._run_operation(
                    state=state,
                    announcement_text=announcement_text,
                    announcement_entities=list(announcement_entities or []),
                    reply_to_id=target_reply_id,
                    strict_reply_target=bool(reply_to_msg_id),
                )
            )
            return True, "🚀 Mention-All operation started."

    async def cancel_operation(self, chat_id: int) -> Tuple[bool, str]:
        """
        Immediately cancels an active Mention-All operation in chat_id without affecting other groups.
        """
        lock = self._get_group_lock(chat_id)
        task_to_wait: Optional[asyncio.Task] = None
        async with lock:
            state = self._states.get(chat_id)
            if not state or not state.is_active:
                return False, "ℹ️ No active Mention-All operation is running in this group."

            task_to_wait = state.task
            state.status = "cancelled"
            if task_to_wait and not task_to_wait.done():
                task_to_wait.cancel()

        if task_to_wait:
            try:
                await asyncio.wait_for(asyncio.shield(task_to_wait), timeout=2.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass

        return True, (
            f"🛑 Mention-All stopped for <b>{html.escape(state.chat_title)}</b> "
            f"(<code>{state.mentioned_count}</code> member(s) mentioned across "
            f"<code>{state.batches_completed}</code> batch(es); sent messages preserved)."
        )

    async def shutdown_all(self) -> None:
        """Cancels all active mention operations cleanly during bot shutdown."""
        tasks = []
        for state in self._states.values():
            if state.task and not state.task.done():
                state.status = "cancelled"
                state.task.cancel()
                tasks.append(state.task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def prune_idle_states(self, max_entries: int = 1000) -> int:
        """Evicts oldest completed/cancelled/failed states when exceeding max_entries."""
        if len(self._states) <= max_entries:
            return 0
        inactive = sorted(
            ((cid, st.finished_at or 0.0) for cid, st in self._states.items() if not st.is_active),
            key=lambda x: x[1],
        )
        to_remove = len(self._states) - max_entries
        removed = 0
        for cid, _ in inactive[:to_remove]:
            self._states.pop(cid, None)
            self._last_manual_trigger_ts.pop(cid, None)
            removed += 1
        return removed

    async def _cancellable_sleep(self, seconds: float) -> None:
        if seconds > 0:
            await asyncio.sleep(seconds)

    async def _send_batch_with_retry(
        self,
        state: MentionOperationState,
        chat_entity: Any,
        announcement_text: str,
        announcement_entities: List[Any],
        members: List[MentionMemberTarget],
        reply_to_id: Optional[int],
        strict_reply_target: bool,
    ) -> None:
        """
        Sends one batch message with FloodWait compliance, native webpage fallback,
        and invalid-mention-entity fallback.
        """
        force_text_url = False
        link_preview = state.link_preview
        fallback_attempts = 0
        flood_retries = 0
        max_flood_retries = 6

        while fallback_attempts < 4:
            text, entities = build_batch_message(
                announcement_text=announcement_text,
                announcement_entities=announcement_entities,
                members=members,
                mention_emoji=state.mention_emoji,
                force_text_url_fallback=force_text_url,
            )
            try:
                await self._mtproto.send_message(
                    chat_entity=chat_entity,
                    message=text,
                    formatting_entities=entities,
                    reply_to=reply_to_id,
                    link_preview=link_preview,
                )
                return
            except errors.FloodWaitError as fw:
                flood_retries += 1
                if flood_retries > max_flood_retries:
                    raise RuntimeError(f"Exceeded max FloodWait retries ({max_flood_retries}).") from fw
                wait_sec = max(int(getattr(fw, "seconds", 5)) + 1, int(self._batch_interval_sec) + 1)
                prev_status = state.status
                state.status = "waiting_flood"
                logger.warning(f"[MENTION-ALL] FloodWait {wait_sec}s in chat {state.chat_id}.")
                await self._cancellable_sleep(wait_sec)
                if state.status == "waiting_flood":
                    state.status = prev_status
            except errors.SlowModeWaitError as sm:
                flood_retries += 1
                if flood_retries > max_flood_retries:
                    raise RuntimeError(f"Exceeded max SlowModeWait retries ({max_flood_retries}).") from sm
                wait_sec = int(getattr(sm, "seconds", 5)) + 1
                prev_status = state.status
                state.status = "waiting_flood"
                await self._cancellable_sleep(wait_sec)
                if state.status == "waiting_flood":
                    state.status = prev_status
            except errors.MessageIdInvalidError as reply_err:
                if strict_reply_target:
                    raise RuntimeError("Original replied message was deleted or became inaccessible.") from reply_err
                # If topic thread stub became invalid, clear reply_to and retry
                fallback_attempts += 1
                reply_to_id = None
            except errors.BadRequestError as bre:
                fallback_attempts += 1
                msg_low = str(bre).lower()
                if strict_reply_target and ("reply" in msg_low or "message_id_invalid" in msg_low or "message not found" in msg_low):
                    raise RuntimeError("Original replied message was deleted or became inaccessible.") from bre
                if link_preview and ("webpage" in msg_low or "media_empty" in msg_low):
                    link_preview = False
                    continue
                if not force_text_url and ("mention" in msg_low or "user_id_invalid" in msg_low or "entity" in msg_low or "privacy" in msg_low):
                    force_text_url = True
                    continue
                raise

        raise RuntimeError("Batch delivery failed after maximum fallback attempts.")

    async def _notify_admin_dm(self, state: MentionOperationState, summary_html: str, is_error_or_partial: bool) -> None:
        """Dispatches private DM status/limitation report respecting group Notification Preferences."""
        if not state.initiator_id or state.initiator_id <= 0:
            return
        s = self._get_settings(state.chat_id)
        if not s.get("mention_notify_dm", True):
            return
        if s.get("mention_notify_errors_only", False) and not is_error_or_partial:
            return

        aiogram_bot = self._get_aiogram_bot()
        if aiogram_bot is None:
            return
        try:
            await aiogram_bot.send_message(
                chat_id=state.initiator_id,
                text=summary_html,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
        except Exception:
            pass

    async def _run_operation(
        self,
        state: MentionOperationState,
        announcement_text: str,
        announcement_entities: List[Any],
        reply_to_id: Optional[int],
        strict_reply_target: bool,
    ) -> None:
        """
        Incrementally streams accessible eligible members from MTProto,
        builds batches of 10 emoji mentions, and dispatches with 2-3s intervals.
        """
        seen_ids: Set[int] = set()
        batch: List[MentionMemberTarget] = []
        retrieved_raw_count = 0
        excluded_bots = 0
        excluded_deleted = 0
        excluded_optout = 0
        bot_api_member_count: Optional[int] = None

        async with self._semaphore:
            try:
                aiogram_bot = self._get_aiogram_bot()
                s = self._get_settings(state.chat_id)
                opted_out_ids = {int(x) for x in s.get("mention_optout_ids", []) if str(x).lstrip("-").isdigit()}
                allow_optout = bool(s.get("mention_allow_optout", True))
                self_bot_id = self._mtproto.bot_id

                if aiogram_bot is not None:
                    try:
                        bot_api_member_count = await aiogram_bot.get_chat_member_count(state.chat_id)
                    except Exception:
                        bot_api_member_count = None

                chat_entity = await self._mtproto.resolve_chat_entity(state.chat_id, aiogram_bot=aiogram_bot)

                async for user, reported_total in self._mtproto.iter_accessible_participants(chat_entity):
                    if state.status == "cancelled":
                        raise asyncio.CancelledError()

                    # Emergency disable check mid-operation
                    if not self._get_settings(state.chat_id).get("mention_all_enabled", True):
                        state.status = "cancelled"
                        raise asyncio.CancelledError()

                    retrieved_raw_count += 1
                    if reported_total is not None:
                        state.reported_total = int(reported_total)

                    uid = int(getattr(user, "id", 0))
                    if not uid or uid == self_bot_id:
                        excluded_bots += 1
                        continue
                    if getattr(user, "bot", False):
                        excluded_bots += 1
                        continue
                    if getattr(user, "deleted", False):
                        excluded_deleted += 1
                        continue
                    if allow_optout and uid in opted_out_ids:
                        excluded_optout += 1
                        continue
                    if uid in seen_ids:
                        continue

                    seen_ids.add(uid)
                    state.eligible_count += 1
                    total_ref = state.reported_total or bot_api_member_count
                    if total_ref is not None:
                        est_rem = max(0, total_ref - retrieved_raw_count)
                        state.remaining_estimate = est_rem + len(batch) + 1

                    target = MentionMemberTarget(
                        user_id=uid,
                        access_hash=int(getattr(user, "access_hash", 0) or 0),
                        first_name=getattr(user, "first_name", None) or "User",
                        username=getattr(user, "username", None),
                    )
                    batch.append(target)

                    if len(batch) >= self._batch_size:
                        if state.batches_completed > 0 and self._batch_interval_sec > 0:
                            await self._cancellable_sleep(self._batch_interval_sec)

                        await self._send_batch_with_retry(
                            state=state,
                            chat_entity=chat_entity,
                            announcement_text=announcement_text,
                            announcement_entities=announcement_entities,
                            members=batch,
                            reply_to_id=reply_to_id,
                            strict_reply_target=strict_reply_target,
                        )
                        state.mentioned_count += len(batch)
                        state.batches_completed += 1
                        if state.remaining_estimate is not None:
                            state.remaining_estimate = max(0, state.remaining_estimate - len(batch))
                        batch.clear()

                # Dispatch remaining < 10 members in final batch
                if batch:
                    if state.batches_completed > 0 and self._batch_interval_sec > 0:
                        await self._cancellable_sleep(self._batch_interval_sec)
                    await self._send_batch_with_retry(
                        state=state,
                        chat_entity=chat_entity,
                        announcement_text=announcement_text,
                        announcement_entities=announcement_entities,
                        members=batch,
                        reply_to_id=reply_to_id,
                        strict_reply_target=strict_reply_target,
                    )
                    state.mentioned_count += len(batch)
                    state.batches_completed += 1
                    batch.clear()

                state.remaining_estimate = 0
                state.status = "completed"

                # Accurately detect partial member retrieval vs actual group headcount
                actual_total = bot_api_member_count or state.reported_total
                if actual_total is not None and retrieved_raw_count < actual_total and (actual_total - retrieved_raw_count) > 2:
                    state.partial_access = True
                    state.partial_reason = (
                        f"Telegram MTProto returned {retrieved_raw_count} of {actual_total} total members "
                        f"(Telegram hides/caps full participant lists in hidden-member or very large groups)."
                    )

                limitation_note = f"\n\n⚠️ <b>Partial Access Notice:</b> {html.escape(state.partial_reason)}" if state.partial_access else ""
                summary = (
                    f"✅ <b>Mention-All Completed</b>\n\n"
                    f"👥 <b>Group:</b> <code>{html.escape(state.chat_title)}</code>\n"
                    f"📣 <b>Members Mentioned:</b> <code>{state.mentioned_count}</code>\n"
                    f"📦 <b>Batches Sent:</b> <code>{state.batches_completed}</code>\n"
                    f"🤖 <b>Excluded:</b> <code>{excluded_bots}</code> bots, <code>{excluded_deleted}</code> deleted, <code>{excluded_optout}</code> opted out"
                    f"{limitation_note}"
                )
                await self._notify_admin_dm(state, summary, is_error_or_partial=state.partial_access)

            except asyncio.CancelledError:
                state.status = "cancelled"
                logger.info(f"[MENTION-ALL] Cancelled in chat {state.chat_id} after {state.mentioned_count} mentions.")
            except (
                errors.ChatAdminRequiredError,
                errors.ChatWriteForbiddenError,
                errors.ChannelPrivateError,
                errors.UserBannedInChannelError,
                errors.ChatRestrictedError,
            ) as perm_err:
                state.status = "failed"
                state.error_message = f"Insufficient Telegram permissions / bot restricted: {redact_secrets(str(perm_err))}"
                await self._notify_admin_dm(
                    state,
                    f"❌ <b>Mention-All Stopped ({html.escape(state.chat_title)})</b>\n\n"
                    f"<b>Reason:</b> <code>{html.escape(state.error_message)}</code>\n"
                    f"📣 <b>Mentioned before stop:</b> <code>{state.mentioned_count}</code>",
                    is_error_or_partial=True,
                )
            except Exception as exc:
                state.status = "failed"
                state.error_message = redact_secrets(str(exc))
                logger.error(f"[MENTION-ALL ERROR] chat={state.chat_id}: {state.error_message}")
                await self._notify_admin_dm(
                    state,
                    f"❌ <b>Mention-All Error ({html.escape(state.chat_title)})</b>\n\n"
                    f"<b>Reason:</b> <code>{html.escape(state.error_message[:300])}</code>\n"
                    f"📣 <b>Mentioned before error:</b> <code>{state.mentioned_count}</code>",
                    is_error_or_partial=True,
                )
            finally:
                seen_ids.clear()
                batch.clear()
                state.finished_at = time.time()
                state.task = None
