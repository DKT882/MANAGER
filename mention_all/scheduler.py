"""
Shared Asynchronous Mention-All Scheduler with Persistent Recovery.
Supports One-Time and Recurring schedules, compound custom durations (e.g. '6h 30m'),
UTC persistence, timezone display, and restart recovery without duplicate runs.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Dict, Optional

from database import DatabaseService
from .engine import DEFAULT_MENTION_EMOJI, MentionAllManager, parse_html_for_telethon, validate_mention_emoji

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore

logger = logging.getLogger("Manager.MentionScheduler")

_SCHEDULE_TOKEN_RE = re.compile(
    r"(\d+)\s*(mo|mon|month|months|w|wk|wks|week|weeks|d|day|days|h|hr|hrs|hour|hours|m|min|mins|minute|minutes|s|sec|secs|second|seconds)\b",
    re.IGNORECASE,
)

_SCHEDULE_UNITS: Dict[str, int] = {
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
    "d": 86400, "day": 86400, "days": 86400,
    "w": 604800, "wk": 604800, "wks": 604800, "week": 604800, "weeks": 604800,
    "mo": 2592000, "mon": 2592000, "month": 2592000, "months": 2592000,
}

MIN_SCHEDULE_SECONDS = 60        # 1 minute minimum to prevent accidental spam loops
MAX_SCHEDULE_SECONDS = 31536000  # 365 days maximum


def parse_mention_schedule_duration(raw: str) -> Optional[int]:
    """
    Parses single or compound scheduling durations such as:
    '30m', '90m', '3h', '6h 30m', '1d', '2h30m', '1d 12h'.
    Enforces bounds [60s, 31536000s]. Returns None if invalid.
    """
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None

    # Allow bare integer as minutes? Require explicit units for clarity unless numeric minutes
    matches = list(_SCHEDULE_TOKEN_RE.finditer(cleaned))
    if not matches:
        return None

    # Verify the entire string is made only of matched duration tokens and whitespace
    covered = "".join(m.group(0) for m in matches)
    stripped_no_ws = re.sub(r"\s+", "", cleaned)
    covered_no_ws = re.sub(r"\s+", "", covered)
    if stripped_no_ws != covered_no_ws:
        return None

    total_seconds = 0
    for m in matches:
        val = int(m.group(1))
        unit_raw = m.group(2)
        unit_key = unit_raw.lower()
        mult = _SCHEDULE_UNITS.get(unit_key)
        if mult is None or val <= 0:
            return None
        total_seconds += val * mult

    if total_seconds < MIN_SCHEDULE_SECONDS or total_seconds > MAX_SCHEDULE_SECONDS:
        return None
    return total_seconds


def format_schedule_interval(seconds: int) -> str:
    """Formats schedule interval seconds cleanly (e.g. 23400 -> '6h 30m')."""
    if seconds <= 0:
        return "0s"
    parts = []
    rem = int(seconds)
    days, rem = divmod(rem, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if mins:
        parts.append(f"{mins}m")
    if secs and not parts:
        parts.append(f"{secs}s")
    return " ".join(parts) if parts else f"{seconds}s"


def get_display_timezone() -> tuple[Any, str]:
    """Resolves configured display timezone (default UTC)."""
    tz_name = (os.getenv("DISPLAY_TIMEZONE") or os.getenv("TZ") or "UTC").strip() or "UTC"
    if tz_name.upper() == "UTC" or ZoneInfo is None:
        return timezone.utc, "UTC"
    try:
        return ZoneInfo(tz_name), tz_name
    except Exception:
        return timezone.utc, "UTC"


def format_display_timestamp(dt: Optional[datetime]) -> str:
    """Formats a UTC datetime using the configured display timezone."""
    if dt is None:
        return "Not scheduled"
    utc_dt = dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    tz_obj, tz_label = get_display_timezone()
    local_dt = utc_dt.astimezone(tz_obj)
    return local_dt.strftime(f"%Y-%m-%d %H:%M:%S {tz_label}")


def _ensure_utc(dt: Optional[Any]) -> Optional[datetime]:
    if dt is None:
        return None
    if isinstance(dt, datetime):
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    if isinstance(dt, str):
        try:
            parsed = datetime.fromisoformat(dt.replace("Z", "+00:00"))
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
        except Exception:
            return None
    return None


class MentionScheduler:
    """
    Lightweight single-task shared asyncio scheduler for all managed groups.
    Avoids per-group polling loops or threads and recovers cleanly after restarts.
    """

    def __init__(
        self,
        mention_manager: MentionAllManager,
        settings_provider: Callable[[int], Dict[str, Any]],
        permission_validator: Callable[[int], Awaitable[bool]],
        title_resolver: Optional[Callable[[int], Awaitable[str]]] = None,
    ) -> None:
        self._manager = mention_manager
        self._get_settings = settings_provider
        self._validate_permissions = permission_validator
        self._resolve_title = title_resolver

        self.schedules: Dict[int, Dict[str, Any]] = {}
        self._wakeup_event = asyncio.Event()
        self._runner_task: Optional[asyncio.Task] = None
        self._stopping = False
        self._lock = asyncio.Lock()

    def get_schedule(self, chat_id: int) -> Dict[str, Any]:
        """Returns existing schedule or an unpersisted default draft for chat_id."""
        sched = self.schedules.get(chat_id)
        if sched is not None:
            return sched
        s = self._get_settings(chat_id)
        return {
            "chat_id": chat_id,
            "enabled": False,
            "mode": "recurring",
            "interval_seconds": 3600,
            "announcement_text": "",
            "next_run_at": None,
            "last_run_at": None,
            "mention_emoji": s.get("mention_emoji", DEFAULT_MENTION_EMOJI),
            "link_preview": bool(s.get("mention_link_preview", True)),
            "creator_id": 0,
            "updated_at": datetime.now(timezone.utc),
        }

    def ensure_schedule_entry(self, chat_id: int) -> Dict[str, Any]:
        if chat_id not in self.schedules:
            self.schedules[chat_id] = self.get_schedule(chat_id)
        return self.schedules[chat_id]

    async def upsert_schedule(
        self,
        chat_id: int,
        creator_id: Optional[int] = None,
        enabled: Optional[bool] = None,
        mode: Optional[str] = None,
        interval_seconds: Optional[int] = None,
        announcement_text: Optional[str] = None,
        reset_timer: bool = False,
        persist: bool = True,
    ) -> Dict[str, Any]:
        """Updates a group's schedule, recalculates next_run_at in UTC, persists, and wakes scheduler."""
        async with self._lock:
            sched = self.ensure_schedule_entry(chat_id)
            s = self._get_settings(chat_id)

            if creator_id is not None and creator_id > 0:
                sched["creator_id"] = int(creator_id)
            if mode in ("once", "recurring"):
                sched["mode"] = mode
            if interval_seconds is not None:
                sched["interval_seconds"] = max(MIN_SCHEDULE_SECONDS, min(MAX_SCHEDULE_SECONDS, int(interval_seconds)))
            if announcement_text is not None:
                sched["announcement_text"] = announcement_text
            if enabled is not None:
                sched["enabled"] = bool(enabled)

            sched["mention_emoji"] = validate_mention_emoji(s.get("mention_emoji", DEFAULT_MENTION_EMOJI)) or DEFAULT_MENTION_EMOJI
            sched["link_preview"] = bool(s.get("mention_link_preview", True))

            now_utc = datetime.now(timezone.utc)
            if sched["enabled"]:
                if reset_timer or sched.get("next_run_at") is None or _ensure_utc(sched.get("next_run_at")) <= now_utc:
                    sched["next_run_at"] = now_utc + timedelta(seconds=int(sched["interval_seconds"]))
            else:
                sched["next_run_at"] = None

            sched["updated_at"] = now_utc
            if persist:
                DatabaseService.save_mention_schedule_background(dict(sched))
            self._wakeup_event.set()
            return sched

    async def delete_schedule(self, chat_id: int) -> None:
        """Removes a group's schedule from memory and persistent storage."""
        async with self._lock:
            self.schedules.pop(chat_id, None)
            DatabaseService.delete_mention_schedule_background(chat_id)
            self._wakeup_event.set()

    async def restore_from_db(self) -> int:
        """
        Restores enabled schedules from MongoDB after startup/redeployment.
        Prevents duplicate or simultaneous missed announcement bursts by advancing
        overdue recurring schedules cleanly into the next future slot.
        """
        loaded = await DatabaseService.load_mention_schedules()
        now_utc = datetime.now(timezone.utc)
        restored_active = 0

        async with self._lock:
            for cid, doc in loaded.items():
                doc["next_run_at"] = _ensure_utc(doc.get("next_run_at"))
                doc["last_run_at"] = _ensure_utc(doc.get("last_run_at"))
                doc["updated_at"] = _ensure_utc(doc.get("updated_at")) or now_utc

                if doc.get("enabled"):
                    interval = max(MIN_SCHEDULE_SECONDS, int(doc.get("interval_seconds", 3600)))
                    nxt = doc.get("next_run_at")
                    mode = doc.get("mode", "recurring")

                    if mode == "recurring":
                        # Advance strictly into the future so downtime never fires multiple missed runs
                        if nxt is None or nxt <= now_utc:
                            if nxt is not None:
                                missed_steps = int((now_utc - nxt).total_seconds() // interval) + 1
                                nxt = nxt + timedelta(seconds=missed_steps * interval)
                            else:
                                nxt = now_utc + timedelta(seconds=interval)
                            doc["next_run_at"] = nxt
                            DatabaseService.save_mention_schedule_background(dict(doc))
                    else:
                        # One-time schedule that elapsed while offline: run once after brief boot stabilization
                        if nxt is None or nxt <= now_utc:
                            doc["next_run_at"] = now_utc + timedelta(seconds=5)
                            DatabaseService.save_mention_schedule_background(dict(doc))

                    restored_active += 1

                self.schedules[cid] = doc

        self._wakeup_event.set()
        logger.info(f"[MENTION-SCHEDULER] Restored {len(loaded)} schedule(s) ({restored_active} active).")
        return restored_active

    def start(self) -> None:
        if self._runner_task is None or self._runner_task.done():
            self._stopping = False
            self._runner_task = asyncio.create_task(self._scheduler_loop())

    async def stop(self) -> None:
        self._stopping = True
        self._wakeup_event.set()
        if self._runner_task and not self._runner_task.done():
            self._runner_task.cancel()
            try:
                await self._runner_task
            except (asyncio.CancelledError, Exception):
                pass

    async def _scheduler_loop(self) -> None:
        """Single shared event-driven scheduler loop (zero busy-waiting)."""
        while not self._stopping:
            try:
                wait_seconds = 60.0
                now_utc = datetime.now(timezone.utc)
                due_chats = []

                async with self._lock:
                    # Clear before scanning so any concurrent upsert_schedule() sets wakeup without race loss
                    self._wakeup_event.clear()
                    for cid, sched in list(self.schedules.items()):
                        if not sched.get("enabled"):
                            continue
                        nxt = _ensure_utc(sched.get("next_run_at"))
                        if nxt is None:
                            continue
                        delta = (nxt - now_utc).total_seconds()
                        if delta <= 0:
                            due_chats.append(cid)
                        else:
                            wait_seconds = min(wait_seconds, delta)

                for cid in due_chats:
                    await self._execute_due_schedule(cid)

                if not due_chats:
                    try:
                        await asyncio.wait_for(self._wakeup_event.wait(), timeout=max(0.2, wait_seconds))
                    except asyncio.TimeoutError:
                        pass
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"[MENTION-SCHEDULER] Loop notice: {e}")
                await asyncio.sleep(5)

    async def _execute_due_schedule(self, chat_id: int) -> None:
        """
        Revalidates permissions and executes a due scheduled mention if no operation is already active.
        Updates next_run_at / disables one-time schedule atomically to prevent duplicate firing.
        """
        async with self._lock:
            sched = self.schedules.get(chat_id)
            if not sched or not sched.get("enabled"):
                return
            now_utc = datetime.now(timezone.utc)
            nxt = _ensure_utc(sched.get("next_run_at"))
            if nxt is None or nxt > now_utc:
                return

            mode = sched.get("mode", "recurring")
            interval = max(MIN_SCHEDULE_SECONDS, int(sched.get("interval_seconds", 3600)))

            # Advance schedule first to guarantee at-most-once firing per slot
            sched["last_run_at"] = now_utc
            if mode == "once":
                sched["enabled"] = False
                sched["next_run_at"] = None
            else:
                sched["next_run_at"] = now_utc + timedelta(seconds=interval)
            sched["updated_at"] = now_utc
            snapshot = dict(sched)
            DatabaseService.save_mention_schedule_background(snapshot)

        # Skip if Mention-All emergency disabled or already running in this group
        s = self._get_settings(chat_id)
        if not s.get("mention_all_enabled", True):
            logger.info(f"[MENTION-SCHEDULER] Skipped chat {chat_id}: Mention-All disabled.")
            return

        if self._manager.is_running(chat_id):
            logger.info(f"[MENTION-SCHEDULER] Skipped chat {chat_id}: Mention-All operation already running.")
            return

        # Revalidate bot permissions (and creator rights if applicable) before dispatching
        try:
            perms_ok = await self._validate_permissions(chat_id)
        except Exception:
            perms_ok = False
        if not perms_ok:
            logger.warning(f"[MENTION-SCHEDULER] Skipped chat {chat_id}: Bot permissions check failed.")
            return

        chat_title = "Group"
        if self._resolve_title:
            try:
                chat_title = await self._resolve_title(chat_id)
            except Exception:
                chat_title = "Group"

        raw_ann = snapshot.get("announcement_text") or ""
        ann_text, ann_entities = parse_html_for_telethon(raw_ann)

        await self._manager.start_operation(
            chat_id=chat_id,
            initiator_id=int(snapshot.get("creator_id", 0) or 0),
            announcement_text=ann_text,
            announcement_entities=ann_entities,
            chat_title=chat_title,
            bypass_cooldown=True,
            is_scheduled=True,
            override_emoji=snapshot.get("mention_emoji") or s.get("mention_emoji", DEFAULT_MENTION_EMOJI),
            override_link_preview=bool(snapshot.get("link_preview", s.get("mention_link_preview", True))),
        )
