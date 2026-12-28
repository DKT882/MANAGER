"""
Pydantic Models, Duration Parsers, Unicode Keyword Normalizers, and Inline Button Builders
for the Advanced Message Scheduling System.
"""

from __future__ import annotations

import ipaddress
import os
import re
import unicodedata
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional, Pattern, Tuple
from urllib.parse import urlparse

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from pydantic import BaseModel, ConfigDict, Field, field_validator

MIN_SCHEDULE_SECONDS = max(5, int(os.getenv("SCHEDULER_MIN_INTERVAL_SEC", "5") or 5))
MAX_SCHEDULE_SECONDS = 31536000  # 365 days

BUTTON_STYLES: Tuple[str, ...] = ("default", "primary", "success", "danger")
SUPPORTED_MSG_TYPES = frozenset({
    "text", "photo", "video", "animation", "audio", "document", "media_group"
})

_DUR_TOKEN_RE = re.compile(
    r"(\d+)\s*(w|wk|wks|week|weeks|d|day|days|h|hr|hrs|hour|hours|m|min|mins|minute|minutes|s|sec|secs|second|seconds)\b",
    re.IGNORECASE,
)

_DUR_UNITS: Dict[str, int] = {
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
    "d": 86400, "day": 86400, "days": 86400,
    "w": 604800, "wk": 604800, "wks": 604800, "week": 604800, "weeks": 604800,
}

_ALLOWED_URL_SCHEMES = frozenset({"http", "https", "tg"})
_BLOCKED_SSRF_HOSTS = frozenset({
    "localhost",
    "localhost.localdomain",
    "metadata.google.internal",
    "metadata",
    "169.254.169.254",
    "100.100.100.200",
})


def _is_unsafe_ssrf_host(hostname: Optional[str]) -> bool:
    """Returns True if hostname points to loopback, private, link-local, or cloud metadata ranges."""
    if not hostname:
        return True
    host = hostname.strip().rstrip(".").lower()
    if not host:
        return True
    if host in _BLOCKED_SSRF_HOSTS or host.endswith((".local", ".localhost", ".internal", ".localdomain")):
        return True
    try:
        ip_obj = ipaddress.ip_address(host)
        if getattr(ip_obj, "ipv4_mapped", None):
            ip_obj = ip_obj.ipv4_mapped
        return bool(
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_reserved
            or ip_obj.is_multicast
            or ip_obj.is_unspecified
        )
    except ValueError:
        return False


def validate_remote_media_url(raw_url: Any) -> Optional[str]:
    """Validates remote media URLs strictly against SSRF, embedded credentials, and unsafe schemes."""
    if not raw_url or not isinstance(raw_url, str):
        return None
    cleaned = raw_url.strip()
    if not cleaned or len(cleaned) > 2048 or any(ch in cleaned for ch in ("\r", "\n", "\x00", " ")):
        return None
    try:
        parsed = urlparse(cleaned)
    except Exception:
        return None
    if (parsed.scheme or "").lower() not in ("http", "https"):
        return None
    if parsed.username or parsed.password:
        return None
    if _is_unsafe_ssrf_host(parsed.hostname):
        return None
    return cleaned


def parse_duration_seconds(
    raw: Any,
    min_sec: int = MIN_SCHEDULE_SECONDS,
    max_sec: int = MAX_SCHEDULE_SECONDS,
) -> Optional[int]:
    """
    Parses duration strings such as '10s', '30s', '1m', '2m', '15m', '1h', '1m 30s'.
    Rejects negative, zero, malformed, or out-of-range inputs.
    """
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        val = int(raw)
        return val if min_sec <= val <= max_sec else None
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or cleaned.startswith("-"):
        return None

    # Allow bare positive integer as seconds only if unambiguous? Prefer explicit units;
    # accept bare digits as seconds for quick UX when >= min_sec.
    if cleaned.isdigit():
        val = int(cleaned)
        return val if min_sec <= val <= max_sec else None

    matches = list(_DUR_TOKEN_RE.finditer(cleaned))
    if not matches:
        return None
    covered = "".join(m.group(0) for m in matches)
    if re.sub(r"\s+", "", cleaned) != re.sub(r"\s+", "", covered):
        return None

    total = 0
    for m in matches:
        amount = int(m.group(1))
        unit = m.group(2).lower()
        mult = _DUR_UNITS.get(unit)
        if mult is None or amount <= 0:
            return None
        total += amount * mult

    if total < min_sec or total > max_sec:
        return None
    return total


def parse_random_duration_range(
    raw: str,
    min_sec: int = MIN_SCHEDULE_SECONDS,
    max_sec: int = MAX_SCHEDULE_SECONDS,
) -> Optional[Tuple[int, int]]:
    """
    Parses random interval range such as '10s,2m' or '30s - 5m'.
    Ensures min <= max and both are within safe bounds.
    """
    if not raw or not isinstance(raw, str):
        return None
    parts = [p.strip() for p in re.split(r"[,;\-–]+", raw.strip()) if p.strip()]
    if len(parts) != 2:
        return None
    low = parse_duration_seconds(parts[0], min_sec=min_sec, max_sec=max_sec)
    high = parse_duration_seconds(parts[1], min_sec=min_sec, max_sec=max_sec)
    if low is None or high is None or low > high:
        return None
    return low, high


def format_duration_compact(seconds: int) -> str:
    """Formats seconds cleanly (e.g. 90 -> '1m 30s', 120 -> '2m')."""
    if seconds <= 0:
        return "0s"
    rem = int(seconds)
    days, rem = divmod(rem, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    parts: List[str] = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if mins:
        parts.append(f"{mins}m")
    if secs:
        parts.append(f"{secs}s")
    return " ".join(parts) if parts else f"{seconds}s"


def normalize_unicode_text(text: str) -> str:
    """Normalizes Unicode text (NFKC) and collapses redundant whitespace."""
    if not text:
        return ""
    norm = unicodedata.normalize("NFKC", text)
    return re.sub(r"\s+", " ", norm).strip()


def normalize_keywords(raw: Any) -> List[str]:
    """
    Parses comma/newline separated keywords or list of keywords:
    - Trims extra whitespace
    - Normalizes Unicode
    - Removes empties and case-insensitive duplicates while preserving order
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        candidates = re.split(r"[,\n]+", raw)
    elif isinstance(raw, (list, tuple, set)):
        candidates = [str(x) for x in raw]
    else:
        return []

    cleaned: List[str] = []
    seen: set[str] = set()
    for item in candidates:
        kw = normalize_unicode_text(str(item))
        if not kw:
            continue
        low = kw.casefold()
        if low not in seen:
            seen.add(low)
            cleaned.append(kw)
    return cleaned


def compile_keyword_matcher(
    keywords: List[str],
    match_mode: str = "contains",
) -> Optional[Any]:
    """
    Compiles normalized keywords into an O(1) set (exact) or single combined regex
    for microsecond-level matching on incoming group messages.
    """
    norm_kws = normalize_keywords(keywords)
    if not norm_kws:
        return None
    mode = (match_mode or "contains").lower()
    if mode == "exact":
        return ("exact", frozenset(k.casefold() for k in norm_kws))
    escaped = [re.escape(k.casefold()) for k in sorted(norm_kws, key=len, reverse=True)]
    if mode == "whole_word":
        # Unicode-aware boundary so multi-word phrases and punctuation match cleanly
        pattern_str = r"(?<!\w)(?:" + "|".join(escaped) + r")(?!\w)"
    else:
        pattern_str = "(?:" + "|".join(escaped) + ")"
    return ("regex", re.compile(pattern_str, re.IGNORECASE | re.UNICODE))


def match_keywords(
    text: Optional[str],
    keywords: List[str],
    match_mode: str = "contains",
    compiled: Optional[Any] = None,
) -> bool:
    """Checks whether incoming text matches any configured keyword/phrase."""
    if not text or not isinstance(text, str):
        return False
    norm_text = normalize_unicode_text(text).casefold()
    if not norm_text:
        return False

    matcher = compiled if compiled is not None else compile_keyword_matcher(keywords, match_mode)
    if matcher is None:
        return False
    kind, payload = matcher
    if kind == "exact":
        return norm_text in payload
    return bool(payload.search(norm_text))


def validate_button_url(raw_url: str) -> Optional[str]:
    """Validates and sanitizes inline button destination URLs."""
    if not raw_url or not isinstance(raw_url, str):
        return None
    cleaned = raw_url.strip()
    if not cleaned or len(cleaned) > 2048 or any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        return None
    if cleaned.startswith("@") and len(cleaned) > 1:
        cleaned = f"https://t.me/{cleaned[1:]}"
    elif re.match(r"^(?:t\.me|telegram\.me)/\S+$", cleaned, re.IGNORECASE):
        cleaned = f"https://{cleaned}"
    try:
        parsed = urlparse(cleaned)
    except Exception:
        return None
    scheme = (parsed.scheme or "").lower()
    if scheme not in _ALLOWED_URL_SCHEMES:
        return None
    if parsed.username or parsed.password:
        return None
    if scheme in ("http", "https"):
        if not parsed.netloc or _is_unsafe_ssrf_host(parsed.hostname):
            return None
    if scheme == "tg" and not (parsed.netloc or parsed.path):
        return None
    return cleaned


class InlineButtonSpec(BaseModel):
    model_config = ConfigDict(extra="ignore")

    text: str = Field(..., min_length=1, max_length=64)
    url: str = Field(..., min_length=1, max_length=2048)
    style: Literal["default", "primary", "success", "danger"] = "default"
    row: int = Field(default=0, ge=0, le=20)
    col: int = Field(default=0, ge=0, le=8)

    @field_validator("text")
    @classmethod
    def _clean_text(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("Button text cannot be empty")
        return s[:64]

    @field_validator("url")
    @classmethod
    def _check_url(cls, v: str) -> str:
        valid = validate_button_url(v)
        if not valid:
            raise ValueError("Invalid button URL (must be http://, https://, or tg://)")
        return valid

    @field_validator("style", mode="before")
    @classmethod
    def _norm_style(cls, v: Any) -> str:
        low = str(v or "default").strip().lower()
        aliases = {"blue": "primary", "green": "success", "red": "danger"}
        low = aliases.get(low, low)
        return low if low in BUTTON_STYLES else "default"


class MediaItemSpec(BaseModel):
    model_config = ConfigDict(extra="ignore")

    type: Literal["photo", "video", "animation", "audio", "document"] = "photo"
    file_id: Optional[str] = Field(default=None, max_length=512)
    url: Optional[str] = Field(default=None, max_length=2048)
    caption: str = Field(default="", max_length=1024)

    @field_validator("url")
    @classmethod
    def _check_media_url(cls, v: Optional[str]) -> Optional[str]:
        if not v or not str(v).strip():
            return None
        valid = validate_remote_media_url(str(v))
        if not valid:
            raise ValueError("Invalid or unsafe media URL (must be public http:// or https:// without credentials)")
        return valid


class MessagePayloadSpec(BaseModel):
    model_config = ConfigDict(extra="ignore")

    msg_type: Literal["text", "photo", "video", "animation", "audio", "document", "media_group"] = "text"
    text: str = Field(default="", max_length=4096)
    caption: str = Field(default="", max_length=1024)
    entities: List[Dict[str, Any]] = Field(default_factory=list)
    media_file_id: Optional[str] = Field(default=None, max_length=512)
    media_url: Optional[str] = Field(default=None, max_length=2048)
    media_items: List[MediaItemSpec] = Field(default_factory=list)
    buttons: List[List[InlineButtonSpec]] = Field(default_factory=list)
    separate_buttons_for_album: bool = True
    disable_web_page_preview: bool = False

    @field_validator("media_url")
    @classmethod
    def _check_top_media_url(cls, v: Optional[str]) -> Optional[str]:
        if not v or not str(v).strip():
            return None
        valid = validate_remote_media_url(str(v))
        if not valid:
            raise ValueError("Invalid or unsafe media URL (must be public http:// or https:// without credentials)")
        return valid

    def has_content(self) -> bool:
        if self.msg_type == "text":
            return bool((self.text or "").strip())
        if self.msg_type == "media_group":
            return len(self.media_items) >= 2 and all(bool(i.file_id or i.url) for i in self.media_items)
        return bool((self.media_file_id or "").strip() or (self.media_url or "").strip())

    def preview_summary(self, max_len: int = 48) -> str:
        raw = (self.text or self.caption or "").strip()
        if not raw:
            if self.msg_type == "media_group":
                raw = f"[{len(self.media_items)} media album]"
            elif self.msg_type != "text":
                raw = f"[{self.msg_type.title()}]"
            else:
                raw = "(Not set)"
        raw = re.sub(r"\s+", " ", raw)
        return raw[:max_len] + ("..." if len(raw) > max_len else "")


def build_aiogram_keyboard(
    buttons: List[Any],
    force_default_style: bool = False,
) -> Optional[InlineKeyboardMarkup]:
    """
    Converts button rows into a Telegram InlineKeyboardMarkup, applying supported
    Telegram Bot API styles ('primary', 'success', 'danger') or omitting for 'default'.
    """
    if not buttons:
        return None
    kb_rows: List[List[InlineKeyboardButton]] = []
    for row in buttons:
        if not isinstance(row, list):
            continue
        btn_row: List[InlineKeyboardButton] = []
        for item in row:
            if isinstance(item, InlineButtonSpec):
                b_text, b_url, b_style = item.text, item.url, item.style
            elif isinstance(item, dict):
                b_text = str(item.get("text") or "").strip()[:64]
                b_url = validate_button_url(str(item.get("url") or ""))
                b_style = str(item.get("style") or "default").lower()
            else:
                continue
            if not b_text or not b_url:
                continue
            kwargs: Dict[str, Any] = {"text": b_text, "url": b_url}
            if not force_default_style and b_style in ("primary", "success", "danger"):
                kwargs["style"] = b_style
            try:
                btn_row.append(InlineKeyboardButton(**kwargs))
            except Exception:
                btn_row.append(InlineKeyboardButton(text=b_text, url=b_url))
        if btn_row:
            kb_rows.append(btn_row)
    return InlineKeyboardMarkup(inline_keyboard=kb_rows) if kb_rows else None


class MessageScheduleModel(BaseModel):
    model_config = ConfigDict(extra="ignore")

    schedule_id: str = Field(default_factory=lambda: uuid.uuid4().hex[:10])
    name: str = Field(..., min_length=1, max_length=80)
    scope: Literal["GLOBAL", "GROUP"] = "GROUP"
    chat_id: Optional[int] = Field(default=None)
    apply_mode: Literal["all", "selected"] = "all"
    included_chat_ids: List[int] = Field(default_factory=list)
    excluded_chat_ids: List[int] = Field(default_factory=list)
    apply_to_new_groups: bool = Field(default=True)

    message: MessagePayloadSpec = Field(default_factory=MessagePayloadSpec)
    delete_previous: bool = Field(default=False)
    auto_reply: bool = Field(default=False)
    pin_message: bool = Field(default=False)
    delete_pin_notif: bool = Field(default=False)

    duration_enabled: bool = Field(default=False)
    duration_mode: Literal["FIXED", "RANDOM"] = "FIXED"
    fixed_seconds: int = Field(default=60, ge=MIN_SCHEDULE_SECONDS, le=MAX_SCHEDULE_SECONDS)
    min_seconds: int = Field(default=10, ge=MIN_SCHEDULE_SECONDS, le=MAX_SCHEDULE_SECONDS)
    max_seconds: int = Field(default=120, ge=MIN_SCHEDULE_SECONDS, le=MAX_SCHEDULE_SECONDS)

    keywords_enabled: bool = Field(default=False)
    keywords: List[str] = Field(default_factory=list)
    keyword_match_mode: Literal["contains", "exact", "whole_word"] = "contains"
    keyword_cooldown_sec: int = Field(default=5, ge=0, le=86400)

    active: bool = Field(default=True)
    creator_id: int = Field(default=0)
    version: int = Field(default=1, ge=1)
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

    @field_validator("name")
    @classmethod
    def _clean_name(cls, v: str) -> str:
        s = re.sub(r"\s+", " ", str(v or "")).strip()
        if not s:
            raise ValueError("Schedule name cannot be empty")
        return s[:80]

    @field_validator("keywords", mode="before")
    @classmethod
    def _norm_kws(cls, v: Any) -> List[str]:
        return normalize_keywords(v)

    def model_post_init(self, __context: Any) -> None:
        if self.scope == "GROUP" and not self.chat_id:
            raise ValueError("Local GROUP schedule must specify chat_id")
        if self.min_seconds > self.max_seconds:
            raise ValueError("min_seconds cannot exceed max_seconds")


class ScheduleExecutionStateModel(BaseModel):
    model_config = ConfigDict(extra="ignore")

    schedule_id: str
    chat_id: int
    prev_message_ids: List[int] = Field(default_factory=list)
    last_execution_at: Optional[datetime] = None
    next_execution_at: Optional[datetime] = None
    last_keyword_execution_at: Optional[datetime] = None
    last_processed_event_key: Optional[str] = None
    status: Literal["idle", "running", "ok", "error", "suspended"] = "idle"
    retry_count: int = Field(default=0, ge=0)
    last_error: Optional[str] = None
    lock_owner: Optional[str] = None
    lock_expires_at: Optional[datetime] = None


class ScheduleExecutionLogModel(BaseModel):
    model_config = ConfigDict(extra="ignore")

    schedule_id: str
    chat_id: int
    trigger_type: Literal["DURATION", "KEYWORD", "TEST"] = "DURATION"
    executed_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    message_ids: List[int] = Field(default_factory=list)
    result: Literal["success", "failed", "skipped"] = "success"
    error: Optional[str] = None
    retry_count: int = Field(default=0, ge=0)
    duration_ms: int = Field(default=0, ge=0)


def sanitize_schedule_for_group_admin(sched: Dict[str, Any], expected_chat_id: int) -> Optional[Dict[str, Any]]:
    """
    Strict scope-isolation barrier: ensures a Telegram group admin or non-owner API client
    can NEVER view or touch GLOBAL schedules or schedules belonging to another group.
    """
    if not sched or not isinstance(sched, dict):
        return None
    if str(sched.get("scope") or "").upper() != "GROUP":
        return None
    try:
        if int(sched.get("chat_id") or 0) != int(expected_chat_id):
            return None
    except (TypeError, ValueError):
        return None
    return sched
