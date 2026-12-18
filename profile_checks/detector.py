"""
Bio Links & Connected Channel Profile Detection Engine.
Uses URL parsing & TLD validation (not naive regex alone) to eliminate false positives
on ordinary text, email addresses, decimals, and punctuation.
Reuses MTProtoBotClient for GetFullUserRequest with TTL caching & in-flight deduplication.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from telethon import errors as tl_errors

logger = logging.getLogger("Manager.ProfileChecks")

# Strip emails cleanly before scanning for scheme-less URLs
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")

# Explicit protocol URLs (http, https, tg://)
_EXPLICIT_URL_RE = re.compile(
    r"(?:https?://|tg://(?:resolve|join|msg_url)\b)[^\s<>\"'\]\)]+",
    re.IGNORECASE,
)

# Telegram short links & scheme-less domain candidates (e.g. t.me/abc, instagram.com/user, bit.ly/xyz)
_DOMAIN_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9_@.\-])"
    r"((?:[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,24})"
    r"(?::\d{1,5})?"
    r"(?:/[^\s<>\"'\]\)]*)?",
    re.IGNORECASE,
)

_HOST_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?$")

# Common non-URL file extensions that should NOT trigger scheme-less domain false positives
_NON_LINK_EXTENSIONS = frozenset({
    "txt", "md", "py", "js", "ts", "json", "yaml", "yml", "csv", "xml",
    "jpg", "jpeg", "png", "gif", "webp", "svg", "mp3", "wav", "ogg", "mp4",
    "mov", "avi", "mkv", "pdf", "doc", "docx", "xls", "xlsx", "ppt", "zip",
    "rar", "tar", "gz", "7z", "exe", "apk", "dll", "log", "env", "ini",
})

# Recognized public TLDs & short-link domains for scheme-less URL validation
KNOWN_PUBLIC_TLDS = frozenset({
    "com", "org", "net", "edu", "gov", "mil", "int", "info", "biz", "name",
    "io", "co", "me", "gg", "ly", "tv", "ai", "app", "dev", "xyz", "site",
    "online", "shop", "store", "club", "vip", "pro", "live", "tech", "link",
    "click", "blog", "work", "page", "news", "media", "fun", "icu", "top",
    "cc", "to", "be", "fm", "am", "im", "is", "it", "es", "fr", "de", "nl",
    "ch", "at", "pl", "uk", "us", "ca", "au", "nz", "in", "pk", "bd", "id",
    "ng", "za", "br", "mx", "ar", "ru", "ua", "by", "kz", "uz", "tr", "ir",
    "ae", "sa", "jp", "kr", "cn", "tw", "hk", "sg", "my", "ph", "vn", "th",
    "so", "sh", "gl", "vc", "ws", "ag", "eu", "asia", "mobi", "tel", "dog",
    "social", "chat", "group", "bot", "space", "cloud", "studio", "agency",
    "network", "digital", "world", "zone", "life", "today", "center", "plus",
})

_TELEGRAM_LINK_HOSTS = frozenset({
    "t.me", "telegram.me", "telegram.dog", "tx.me",
})


def _strip_trailing_punct(token: str) -> str:
    return token.rstrip(".,;:!?)\"'`]")


def _is_valid_hostname(host: str, explicit_scheme: bool) -> bool:
    if not host or "." not in host:
        return False
    lower_host = host.lower().strip(".")
    if lower_host.startswith("-") or lower_host.endswith("-") or "_" in lower_host:
        return False

    parts = lower_host.split(".")
    if any(not _HOST_LABEL_RE.match(p) for p in parts):
        return False

    tld = parts[-1]
    if explicit_scheme:
        return len(tld) >= 2 and tld.isalpha()

    # For scheme-less domains: exclude ordinary file names unless TLD is a known public TLD
    if tld in _NON_LINK_EXTENSIONS:
        return False
    return tld in KNOWN_PUBLIC_TLDS or lower_host in _TELEGRAM_LINK_HOSTS


def extract_bio_links(bio_text: Optional[str]) -> List[str]:
    """
    Extracts validated promotional/social/Telegram URLs from a user's Telegram biography.
    Uses urlparse validation and TLD/email filtering so ordinary text, emails,
    version numbers, and trailing punctuation do not trigger false positives.
    """
    if not bio_text or not isinstance(bio_text, str):
        return []

    # Mask emails cleanly so 'name@domain.com' is never misclassified as a promotional link
    scrubbed = _EMAIL_RE.sub(" ", bio_text)
    found: List[str] = []
    seen_norm: set[str] = set()

    # 1. Explicit protocol URLs (http://, https://, tg://)
    for match in _EXPLICIT_URL_RE.finditer(scrubbed):
        raw_tok = _strip_trailing_punct(match.group(0))
        try:
            parsed = urlparse(raw_tok)
        except Exception:
            continue
        scheme = (parsed.scheme or "").lower()
        if scheme == "tg":
            norm = raw_tok.lower()
            if norm not in seen_norm:
                seen_norm.add(norm)
                found.append(raw_tok)
            continue
        if scheme in ("http", "https"):
            host = parsed.hostname or ""
            if _is_valid_hostname(host, explicit_scheme=True):
                norm = raw_tok.lower()
                if norm not in seen_norm:
                    seen_norm.add(norm)
                    found.append(raw_tok)

    # Mask explicit URLs before checking scheme-less domain candidates
    scrubbed_no_explicit = _EXPLICIT_URL_RE.sub(" ", scrubbed)

    # 2. Scheme-less URLs (t.me/..., telegram.me/..., instagram.com/..., www.example.com, mysite.io)
    for match in _DOMAIN_CANDIDATE_RE.finditer(scrubbed_no_explicit):
        raw_tok = _strip_trailing_punct(match.group(0))
        try:
            parsed = urlparse(f"https://{raw_tok}")
        except Exception:
            continue
        host = (parsed.hostname or "").lower()
        if not _is_valid_hostname(host, explicit_scheme=False):
            continue

        # Require either Telegram host, explicit path/query, 'www.' prefix, or clear standalone domain
        has_path = bool(parsed.path and parsed.path != "/") or bool(parsed.query)
        if host in _TELEGRAM_LINK_HOSTS or host.startswith("www.") or has_path or len(host.split(".")) >= 2:
            norm = f"https://{raw_tok}".lower()
            if norm not in seen_norm and not any(raw_tok.lower() in s for s in seen_norm):
                seen_norm.add(norm)
                found.append(raw_tok)

    return found


@dataclass(slots=True)
class ProfileSnapshot:
    """Ephemeral TTL-cached snapshot of a user's Telegram profile metadata."""
    user_id: int
    bio_available: bool = False
    bio_text: Optional[str] = None
    channel_available: bool = False
    personal_channel_id: Optional[int] = None
    personal_channel_title: Optional[str] = None
    personal_channel_username: Optional[str] = None
    fetched_at: float = 0.0
    source: str = "unavailable"


class ProfileInspectionService:
    """
    Asynchronous, rate-limit-aware profile verification engine with:
    - Bounded in-memory TTL cache (default 300s / 5 min)
    - In-flight request deduplication for simultaneous messages from same member
    - Configurable concurrency limit semaphore
    - Graceful FloodWait & unavailable-profile handling (never punishes on fetch failure)
    """

    def __init__(
        self,
        ttl_seconds: Optional[float] = None,
        max_cache_entries: Optional[int] = None,
        max_concurrency: Optional[int] = None,
    ) -> None:
        try:
            self._ttl = float(ttl_seconds if ttl_seconds is not None else os.getenv("PROFILE_CACHE_TTL_SEC", "300"))
        except (ValueError, TypeError):
            self._ttl = 300.0
        self._ttl = max(5.0, self._ttl)

        try:
            self._max_entries = int(max_cache_entries if max_cache_entries is not None else os.getenv("PROFILE_CACHE_MAX_ENTRIES", "1500"))
        except (ValueError, TypeError):
            self._max_entries = 1500
        self._max_entries = max(50, self._max_entries)

        try:
            conc = int(max_concurrency if max_concurrency is not None else os.getenv("PROFILE_CHECK_MAX_CONCURRENCY", "5"))
        except (ValueError, TypeError):
            conc = 5
        self._max_concurrency = max(1, conc)
        self._sem_by_loop: Dict[int, asyncio.Semaphore] = {}

        self._cache: Dict[int, ProfileSnapshot] = {}
        self._in_flight: Dict[int, Tuple[int, asyncio.Task]] = {}
        self._flood_until: float = 0.0

    def _get_semaphore(self) -> asyncio.Semaphore:
        loop_id = id(asyncio.get_running_loop())
        sem = self._sem_by_loop.get(loop_id)
        if sem is None:
            if len(self._sem_by_loop) > 8:
                self._sem_by_loop.clear()
            sem = asyncio.Semaphore(self._max_concurrency)
            self._sem_by_loop[loop_id] = sem
        return sem

    def cache_size(self) -> int:
        return len(self._cache)

    def invalidate_user(self, user_id: int) -> None:
        self._cache.pop(int(user_id), None)

    def clear_cache(self) -> None:
        self._cache.clear()

    def prune_expired(self) -> int:
        """Removes expired or overflow entries to keep RAM strictly bounded."""
        now = time.monotonic()
        expired = [uid for uid, snap in list(self._cache.items()) if (now - snap.fetched_at) >= self._ttl]
        for uid in expired:
            self._cache.pop(uid, None)
        removed = len(expired)

        if len(self._cache) > self._max_entries:
            oldest = sorted(self._cache.items(), key=lambda kv: kv[1].fetched_at)
            excess = len(self._cache) - self._max_entries
            for uid, _ in oldest[:excess]:
                self._cache.pop(uid, None)
                removed += 1
        return removed

    async def get_profile(
        self,
        user_id: int,
        mtproto_client: Any = None,
        aiogram_bot: Any = None,
        username: Optional[str] = None,
        chat_id: Optional[int] = None,
        message_id: Optional[int] = None,
        need_channel: bool = False,
    ) -> ProfileSnapshot:
        """
        Retrieves member profile metadata from TTL cache, in-flight shared task,
        MTProtoBotClient (primary), or Bot API get_chat fallback.
        Never raises or punishes when profile retrieval fails.
        """
        uid = int(user_id)
        now = time.monotonic()

        cached = self._cache.get(uid)
        if cached is not None and (now - cached.fetched_at) < self._ttl:
            # Ensure cache covers requested capability if MTProto wasn't needed earlier
            if not need_channel or cached.channel_available:
                return cached

        # Deduplicate simultaneous fetches for the exact same user on the same event loop
        loop_id = id(asyncio.get_running_loop())
        existing = self._in_flight.get(uid)
        if existing is not None and existing[0] == loop_id and not existing[1].done():
            return await existing[1]

        task = asyncio.create_task(
            self._fetch_profile_worker(
                user_id=uid,
                mtproto_client=mtproto_client,
                aiogram_bot=aiogram_bot,
                username=username,
                chat_id=chat_id,
                message_id=message_id,
            )
        )
        self._in_flight[uid] = (loop_id, task)
        try:
            return await task
        finally:
            cur = self._in_flight.get(uid)
            if cur is not None and cur[1] is task:
                self._in_flight.pop(uid, None)

    async def _fetch_profile_worker(
        self,
        user_id: int,
        mtproto_client: Any,
        aiogram_bot: Any,
        username: Optional[str],
        chat_id: Optional[int],
        message_id: Optional[int],
    ) -> ProfileSnapshot:
        now = time.monotonic()
        if now < self._flood_until:
            return ProfileSnapshot(user_id=user_id, fetched_at=now, source="flood_cooldown")

        sem = self._get_semaphore()
        async with sem:
            # Double-check cache after acquiring semaphore
            cached = self._cache.get(user_id)
            if cached is not None and (time.monotonic() - cached.fetched_at) < self._ttl:
                return cached

            snap: Optional[ProfileSnapshot] = None

            # 1. Primary MTProto GetFullUserRequest via existing MTProtoBotClient
            if mtproto_client is not None and getattr(mtproto_client, "is_configured", False):
                try:
                    data = await mtproto_client.get_full_user_profile(
                        user_id=user_id,
                        username=username,
                        chat_id=chat_id,
                        message_id=message_id,
                        aiogram_bot=aiogram_bot,
                    )
                    snap = ProfileSnapshot(
                        user_id=user_id,
                        bio_available=bool(data.get("bio_available", False)),
                        bio_text=data.get("bio_text") or "",
                        channel_available=bool(data.get("channel_available", False)),
                        personal_channel_id=data.get("personal_channel_id"),
                        personal_channel_title=data.get("personal_channel_title"),
                        personal_channel_username=data.get("personal_channel_username"),
                        fetched_at=time.monotonic(),
                        source="mtproto",
                    )
                except tl_errors.FloodWaitError as fw:
                    wait_s = min(300.0, float(getattr(fw, "seconds", 10)) + 1.0)
                    self._flood_until = time.monotonic() + wait_s
                    logger.warning(f"[PROFILE CHECK] MTProto FloodWait {wait_s:.0f}s; skipping profile check safely.")
                    return ProfileSnapshot(user_id=user_id, fetched_at=time.monotonic(), source="flood_wait")
                except Exception as mt_err:
                    logger.debug(f"[PROFILE CHECK] MTProto full user fallback for {user_id}: {type(mt_err).__name__}")

            # 2. Bot API get_chat(user_id) fallback if MTProto unconfigured or unavailable
            if snap is None and aiogram_bot is not None:
                try:
                    chat_info = await aiogram_bot.get_chat(user_id)
                    p_chat = getattr(chat_info, "personal_chat", None)
                    p_chan_id = getattr(p_chat, "id", None) if p_chat is not None else None
                    p_chan_title = getattr(p_chat, "title", None) if p_chat is not None else None
                    p_chan_uname = getattr(p_chat, "username", None) if p_chat is not None else None
                    has_pchat_attr = hasattr(chat_info, "personal_chat")
                    snap = ProfileSnapshot(
                        user_id=user_id,
                        bio_available=True,
                        bio_text=getattr(chat_info, "bio", None) or "",
                        channel_available=has_pchat_attr,
                        personal_channel_id=int(p_chan_id) if p_chan_id else None,
                        personal_channel_title=p_chan_title,
                        personal_channel_username=p_chan_uname,
                        fetched_at=time.monotonic(),
                        source="bot_api",
                    )
                except Exception as bot_err:
                    err_low = str(bot_err).lower()
                    if "retry after" in err_low or "too many requests" in err_low:
                        self._flood_until = time.monotonic() + 15.0
                    logger.debug(f"[PROFILE CHECK] Bot API get_chat unavailable for {user_id}: {type(bot_err).__name__}")

            if snap is None:
                # Negative-cache unavailable lookups briefly (30s) or return uncached unavailable snapshot
                return ProfileSnapshot(user_id=user_id, fetched_at=time.monotonic(), source="unavailable")

            if len(self._cache) >= self._max_entries:
                self.prune_expired()
            self._cache[user_id] = snap
            return snap
