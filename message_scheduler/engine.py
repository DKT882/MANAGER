"""
Centralized Asynchronous Message Scheduler Engine.
Handles Fixed & Random duration triggers, Unicode-normalized keyword triggers,
Auto-Reply targeting, Delete-Previous tracking, Media/Album file_id reuse,
Global vs Group scope isolation, restart recovery, and bounded concurrency.
"""

from __future__ import annotations

import asyncio
import copy
import html
import logging
import os
import random
import re
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Coroutine, Deque, Dict, Iterable, List, Optional, Tuple

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.types import (
    InputMediaAudio,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
)

from database import DatabaseService
from .models import (
    MAX_SCHEDULE_SECONDS,
    MIN_SCHEDULE_SECONDS,
    MessageScheduleModel,
    ScheduleExecutionLogModel,
    ScheduleExecutionStateModel,
    build_aiogram_keyboard,
    compile_keyword_matcher,
    format_duration_compact,
    match_keywords,
    normalize_keywords,
)

logger = logging.getLogger("Manager.MessageScheduler")


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(dt: Any) -> Optional[datetime]:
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


def _extract_sent_file_id(sent_msg: Any, msg_type: str) -> Optional[str]:
    try:
        if msg_type == "photo" and getattr(sent_msg, "photo", None):
            return sent_msg.photo[-1].file_id
        if msg_type == "video" and getattr(sent_msg, "video", None):
            return sent_msg.video.file_id
        if msg_type == "animation" and getattr(sent_msg, "animation", None):
            return sent_msg.animation.file_id
        if msg_type == "audio" and getattr(sent_msg, "audio", None):
            return sent_msg.audio.file_id
        if msg_type == "document" and getattr(sent_msg, "document", None):
            return sent_msg.document.file_id
    except Exception:
        pass
    return None


class _AsyncRateLimiter:
    """Sliding-window async pacer enforcing both bot-wide and per-group message rate limits."""

    def __init__(self, max_hits: float, window_sec: float) -> None:
        self._max_hits = max(1, int(max_hits))
        self._window = max(0.05, float(window_sec))
        self._hits: Deque[float] = deque()

    def clear(self) -> None:
        self._hits.clear()

    def reserve_delay(self) -> float:
        """Records a slot now if below limit, or returns delay needed until a slot frees."""
        now = time.monotonic()
        while self._hits and (now - self._hits[0]) >= self._window:
            self._hits.popleft()
        if len(self._hits) < self._max_hits:
            self._hits.append(now)
            return 0.0
        return max(0.01, (self._hits[0] + self._window) - now)


class MessageSchedulerEngine:
    """
    Single-loop asynchronous scheduler supporting multiple local & global schedules
    with cached keyword matchers, per-group isolation, global + per-group rate limits,
    and atomic MongoDB persistence.
    """

    def __init__(
        self,
        bot_provider: Callable[[], Optional[Bot]],
        eligible_groups_provider: Callable[[], Iterable[int]],
        max_concurrency: Optional[int] = None,
        global_rate_per_sec: Optional[float] = None,
        group_rate_per_min: Optional[int] = None,
        min_group_gap_sec: float = 0.15,
        mtproto_client: Optional[Any] = None,
    ) -> None:
        self._get_bot = bot_provider
        self._get_eligible_groups = eligible_groups_provider
        self._mtproto_client = mtproto_client
        self._pin_cleanup_targets: Deque[Tuple[int, int]] = deque(maxlen=500)
        conc = max_concurrency if max_concurrency is not None else int(os.getenv("SCHEDULER_MAX_CONCURRENCY", "5") or 5)
        self._semaphore = asyncio.Semaphore(max(1, conc))
        self._max_in_flight = max(120, conc * 25)
        self._worker_id = f"worker-{uuid.uuid4().hex[:8]}"

        g_rate = global_rate_per_sec if global_rate_per_sec is not None else float(os.getenv("SCHEDULER_GLOBAL_RATE_PER_SEC", "25") or 25)
        grp_rate = group_rate_per_min if group_rate_per_min is not None else int(os.getenv("SCHEDULER_GROUP_RATE_PER_MIN", "18") or 18)
        self._global_limiter = _AsyncRateLimiter(max(1, int(g_rate)), 1.0)
        self._group_limiter_max = max(1, int(grp_rate))
        self._group_limiters: Dict[int, _AsyncRateLimiter] = {}
        self._min_group_gap_sec = max(0.0, float(min_group_gap_sec))

        # Core RAM caches (invalidated immediately on schedule updates)
        self._schedules: Dict[str, Dict[str, Any]] = {}
        self._group_local_index: Dict[int, List[str]] = {}
        self._global_ids: List[str] = []
        # Fast O(1) lookup rules per global schedule: sid -> (apply_mode, included_frozenset, excluded_frozenset)
        self._global_target_rules: Dict[str, Tuple[str, frozenset[int], frozenset[int]]] = {}
        self._keyword_cache: Dict[str, Tuple[int, Any]] = {}  # schedule_id -> (version, compiled_matcher)

        # Execution state keyed by (schedule_id, chat_id)
        self._states: Dict[Tuple[str, int], Dict[str, Any]] = {}
        self._exec_locks: Dict[Tuple[str, int], asyncio.Lock] = {}
        self._running_jobs: set[Tuple[str, int]] = set()
        self._job_tasks: Dict[Tuple[str, int], set[asyncio.Task]] = {}
        self._group_last_send_mono: Dict[int, float] = {}

        # Latest eligible non-bot user message per group for Duration Auto-Reply
        # chat_id -> (message_id, message_thread_id, monotonic_ts)
        self._latest_user_msg: Dict[int, Tuple[int, Optional[int], float]] = {}

        # Recent event deduplication ring & bounded execution logs
        self._recent_events: Deque[Tuple[str, int, int]] = deque(maxlen=4000)
        self._recent_logs: Deque[Dict[str, Any]] = deque(maxlen=300)

        self._stats: Dict[str, int] = {
            "messages_sent": 0,
            "failed_executions": 0,
            "duration_triggers": 0,
            "keyword_triggers": 0,
            "rate_limit_waits": 0,
            "queue_dropped": 0,
        }

        self._wakeup = asyncio.Event()
        self._loop_task: Optional[asyncio.Task] = None
        self._running = False
        self._in_flight: set[asyncio.Task] = set()

    def consume_pin_cleanup_target(self, chat_id: int, message_id: int) -> bool:
        """Consumes a scheduled pin-cleanup marker when Bot API delivers F.pinned_message."""
        if not message_id:
            return False
        pair = (int(chat_id), int(message_id))
        if pair in self._pin_cleanup_targets:
            try:
                self._pin_cleanup_targets.remove(pair)
            except ValueError:
                pass
            return True
        return False

    # ------------------------------------------------------------------
    # Lifecycle & Restart Recovery
    # ------------------------------------------------------------------
    def _get_lock(self, schedule_id: str, chat_id: int) -> asyncio.Lock:
        key = (schedule_id, int(chat_id))
        lock = self._exec_locks.get(key)
        if lock is None:
            if len(self._exec_locks) > 5000:
                unlocked = [k for k, v in self._exec_locks.items() if not v.locked()]
                for k in unlocked[:2500]:
                    self._exec_locks.pop(k, None)
            lock = asyncio.Lock()
            self._exec_locks[key] = lock
        return lock

    def _rebuild_indexes(self) -> None:
        local_idx: Dict[int, List[str]] = {}
        g_ids: List[str] = []
        g_rules: Dict[str, Tuple[str, frozenset[int], frozenset[int]]] = {}
        for sid, sched in self._schedules.items():
            if sched.get("scope") == "GLOBAL":
                g_ids.append(sid)
                apply_mode = str(sched.get("apply_mode", "all") or "all").lower()
                inc = frozenset(int(c) for c in (sched.get("included_chat_ids") or []) if int(c) < 0)
                exc = frozenset(int(c) for c in (sched.get("excluded_chat_ids") or []))
                g_rules[sid] = (apply_mode, inc, exc)
            else:
                cid = sched.get("chat_id")
                if cid is not None:
                    local_idx.setdefault(int(cid), []).append(sid)
        self._group_local_index = local_idx
        self._global_ids = g_ids
        self._global_target_rules = g_rules

    def _is_global_targeted(self, sid: str, chat_id: int) -> bool:
        rule = self._global_target_rules.get(sid)
        if not rule:
            return False
        apply_mode, inc, exc = rule
        if chat_id in exc:
            return False
        if apply_mode == "selected":
            return chat_id in inc
        return True

    def _invalidate_keyword_cache(self, schedule_id: Optional[str] = None) -> None:
        if schedule_id is not None:
            self._keyword_cache.pop(schedule_id, None)
        else:
            self._keyword_cache.clear()

    def _get_compiled_keywords(self, sched: Dict[str, Any]) -> Optional[Any]:
        sid = sched["schedule_id"]
        ver = int(sched.get("version", 1))
        cached = self._keyword_cache.get(sid)
        if cached and cached[0] == ver:
            return cached[1]
        compiled = compile_keyword_matcher(
            sched.get("keywords", []),
            sched.get("keyword_match_mode", "contains"),
        )
        self._keyword_cache[sid] = (ver, compiled)
        return compiled

    def _compute_next_interval_sec(self, sched: Dict[str, Any]) -> int:
        if str(sched.get("duration_mode", "FIXED")).upper() == "RANDOM":
            low = max(MIN_SCHEDULE_SECONDS, int(sched.get("min_seconds", 10) or 10))
            high = max(low, int(sched.get("max_seconds", low) or low))
            return random.randint(low, min(MAX_SCHEDULE_SECONDS, high))
        return max(MIN_SCHEDULE_SECONDS, min(MAX_SCHEDULE_SECONDS, int(sched.get("fixed_seconds", 60) or 60)))

    def resolve_target_groups(self, sched: Dict[str, Any]) -> List[int]:
        """Resolves all target chat_ids applicable to a schedule."""
        if sched.get("scope") == "GROUP":
            cid = sched.get("chat_id")
            return [int(cid)] if cid else []

        eligible = {int(c) for c in self._get_eligible_groups() if int(c) < 0}
        excluded = {int(c) for c in (sched.get("excluded_chat_ids") or [])}
        apply_mode = str(sched.get("apply_mode", "all") or "all").lower()
        included = {int(c) for c in (sched.get("included_chat_ids") or []) if int(c) < 0}

        if apply_mode == "selected":
            targets = included - excluded
        else:
            # All eligible connected groups + explicitly included minus excluded
            targets = (eligible | included) - excluded
        return sorted(targets)

    def _ensure_state(self, schedule_id: str, chat_id: int, sched: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        key = (schedule_id, int(chat_id))
        st = self._states.get(key)
        if st is None:
            st = ScheduleExecutionStateModel(schedule_id=schedule_id, chat_id=int(chat_id)).model_dump()
            if sched and sched.get("active") and sched.get("duration_enabled"):
                st["next_execution_at"] = _utc_now() + timedelta(seconds=self._compute_next_interval_sec(sched))
            self._states[key] = st
        return st

    def _sync_states_for_schedule(self, sched: Dict[str, Any], reset_timers: bool = False) -> None:
        sid = sched["schedule_id"]
        now = _utc_now()
        targets = self.resolve_target_groups(sched)
        for cid in targets:
            st = self._ensure_state(sid, cid, sched)
            if sched.get("active") and sched.get("duration_enabled"):
                if reset_timers or not _ensure_utc(st.get("next_execution_at")):
                    st["next_execution_at"] = now + timedelta(seconds=self._compute_next_interval_sec(sched))
                    if st.get("status") == "suspended":
                        st["status"] = "idle"
                    DatabaseService.upsert_schedule_state_background(st)
            else:
                if st.get("next_execution_at") is not None:
                    st["next_execution_at"] = None
                    DatabaseService.upsert_schedule_state_background(st)

    async def hydrate_and_recover(self) -> int:
        """Loads schedules & states from MongoDB and recovers safely after restarts."""
        docs = await DatabaseService.load_all_message_schedules()
        state_docs = await DatabaseService.load_all_schedule_states()

        self._schedules.clear()
        for raw in docs:
            try:
                model = MessageScheduleModel.model_validate(raw)
                self._schedules[model.schedule_id] = model.model_dump()
            except Exception as e:
                logger.warning("Skipping invalid schedule record: %s", e)

        now = _utc_now()
        self._states.clear()
        for sraw in state_docs:
            try:
                st = ScheduleExecutionStateModel.model_validate(sraw).model_dump()
                recovered_lock = (st.get("status") == "running") or bool(st.get("lock_owner"))
                # Recover abandoned locks or interrupted 'running' states
                if st.get("status") == "running":
                    st["status"] = "idle"
                st["lock_owner"] = None
                st["lock_expires_at"] = None
                sched = self._schedules.get(st["schedule_id"])
                if sched and sched.get("active") and sched.get("duration_enabled"):
                    nxt = _ensure_utc(st.get("next_execution_at"))
                    # Never fire missed bursts simultaneously after downtime
                    if nxt is None or nxt <= now:
                        st["next_execution_at"] = now + timedelta(seconds=self._compute_next_interval_sec(sched))
                else:
                    st["next_execution_at"] = None
                self._states[(st["schedule_id"], int(st["chat_id"]))] = st
                if recovered_lock and sched:
                    DatabaseService.upsert_schedule_state_background(st)
            except Exception as e:
                logger.warning("Skipping invalid schedule state: %s", e)

        self._rebuild_indexes()
        self._invalidate_keyword_cache()
        for sched in self._schedules.values():
            self._sync_states_for_schedule(sched, reset_timers=False)

        self._wakeup.set()
        return len(self._schedules)

    def start(self) -> None:
        if self._running and self._loop_task and not self._loop_task.done():
            return
        self._running = True
        self._loop_task = asyncio.create_task(self._scheduler_loop())

    async def stop(self) -> None:
        self._running = False
        self._wakeup.set()
        if self._loop_task and not self._loop_task.done():
            self._loop_task.cancel()
            try:
                await self._loop_task
            except asyncio.CancelledError:
                pass
        pending = [t for t in list(self._in_flight) if not t.done()]
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._in_flight.clear()
        self._running_jobs.clear()
        self._job_tasks.clear()

    def clear_runtime_state(self) -> None:
        """Clears in-memory caches cleanly (primarily for unit tests)."""
        self._schedules.clear()
        self._group_local_index.clear()
        self._global_ids.clear()
        self._global_target_rules.clear()
        self._keyword_cache.clear()
        self._states.clear()
        self._exec_locks.clear()
        self._running_jobs.clear()
        self._job_tasks.clear()
        self._latest_user_msg.clear()
        self._recent_events.clear()
        self._recent_logs.clear()
        self._group_last_send_mono.clear()
        self._global_limiter.clear()
        self._group_limiters.clear()
        for k in self._stats:
            self._stats[k] = 0

    def on_new_group_connected(self, chat_id: int) -> None:
        """Applies active GLOBAL schedules with apply_to_new_groups=True when a new group connects."""
        cid = int(chat_id)
        if cid >= 0:
            return
        now = _utc_now()
        changed = False
        for sid in list(self._global_ids):
            sched = self._schedules.get(sid)
            if not sched or not sched.get("active") or not sched.get("apply_to_new_groups", True):
                continue
            if str(sched.get("apply_mode", "all")).lower() != "all":
                continue
            if cid in {int(x) for x in (sched.get("excluded_chat_ids") or [])}:
                continue
            if (sid, cid) not in self._states:
                st = self._ensure_state(sid, cid, sched)
                if sched.get("duration_enabled"):
                    st["next_execution_at"] = now + timedelta(seconds=self._compute_next_interval_sec(sched))
                DatabaseService.upsert_schedule_state_background(st)
                changed = True
        if changed:
            self._wakeup.set()

    # ------------------------------------------------------------------
    # CRUD & Schedule Management
    # ------------------------------------------------------------------
    async def create_schedule(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        model = MessageScheduleModel.model_validate(payload)
        data = model.model_dump()
        self._schedules[model.schedule_id] = data
        self._rebuild_indexes()
        self._invalidate_keyword_cache(model.schedule_id)
        self._sync_states_for_schedule(data, reset_timers=True)
        await DatabaseService.upsert_message_schedule(data)
        self._wakeup.set()
        return copy.deepcopy(data)

    def _cancel_schedule_tasks(self, schedule_id: str) -> None:
        for (sid, cid), tasks in list(self._job_tasks.items()):
            if sid != schedule_id:
                continue
            for t in list(tasks):
                if not t.done():
                    t.cancel()

    async def update_schedule(
        self,
        schedule_id: str,
        updates: Dict[str, Any],
        reset_timers: bool = True,
    ) -> Optional[Dict[str, Any]]:
        cur = self._schedules.get(schedule_id)
        if not cur:
            return None
        merged = copy.deepcopy(cur)
        for k, v in updates.items():
            if k in ("schedule_id", "created_at"):
                continue
            if k == "message" and isinstance(v, dict):
                cur_msg = dict(merged.get("message") or {})
                cur_msg.update(v)
                merged["message"] = cur_msg
            else:
                merged[k] = v
        merged["version"] = int(cur.get("version", 1)) + 1
        merged["updated_at"] = _utc_now()
        model = MessageScheduleModel.model_validate(merged)
        data = model.model_dump()
        self._schedules[schedule_id] = data
        self._rebuild_indexes()
        self._invalidate_keyword_cache(schedule_id)
        if reset_timers or not data.get("active"):
            self._cancel_schedule_tasks(schedule_id)
        self._sync_states_for_schedule(data, reset_timers=reset_timers)
        await DatabaseService.upsert_message_schedule(data)
        self._wakeup.set()
        return copy.deepcopy(data)

    async def set_schedule_active(self, schedule_id: str, active: bool) -> Optional[Dict[str, Any]]:
        if not active:
            self._cancel_schedule_tasks(schedule_id)
        return await self.update_schedule(schedule_id, {"active": bool(active)}, reset_timers=bool(active))

    async def delete_schedule(self, schedule_id: str) -> bool:
        if schedule_id not in self._schedules:
            return False
        self._schedules.pop(schedule_id, None)
        self._cancel_schedule_tasks(schedule_id)
        self._invalidate_keyword_cache(schedule_id)
        self._rebuild_indexes()
        for key in [k for k in self._states if k[0] == schedule_id]:
            self._states.pop(key, None)
        await DatabaseService.delete_message_schedule(schedule_id)
        self._wakeup.set()
        return True

    async def purge_group(self, chat_id: int) -> int:
        """Deletes all local schedules and clears runtime state/locks for a removed/inactive group."""
        cid = int(chat_id)
        removed = 0
        local_ids = [
            sid for sid, sched in list(self._schedules.items())
            if sched.get("scope") == "GROUP" and int(sched.get("chat_id") or 0) == cid
        ]
        for sid in local_ids:
            if await self.delete_schedule(sid):
                removed += 1

        # Cancel any tasks & strip per-group states/locks/rate limiters (including Global states for cid)
        for (sid, jcid), tasks in list(self._job_tasks.items()):
            if jcid == cid:
                for t in list(tasks):
                    if not t.done():
                        t.cancel()
        for key in [k for k in self._states if k[1] == cid]:
            self._states.pop(key, None)
        for key in [k for k in self._exec_locks if k[1] == cid]:
            self._exec_locks.pop(key, None)
        for key in [k for k in self._running_jobs if k[1] == cid]:
            self._running_jobs.discard(key)
        self._latest_user_msg.pop(cid, None)
        self._group_last_send_mono.pop(cid, None)
        self._group_limiters.pop(cid, None)

        # Remove cid from GLOBAL included/excluded lists in RAM cache
        for sid in list(self._global_ids):
            gs = self._schedules.get(sid)
            if gs:
                if cid in (gs.get("included_chat_ids") or []):
                    gs["included_chat_ids"] = [x for x in gs["included_chat_ids"] if int(x) != cid]
                if cid in (gs.get("excluded_chat_ids") or []):
                    gs["excluded_chat_ids"] = [x for x in gs["excluded_chat_ids"] if int(x) != cid]
        self._rebuild_indexes()
        return removed

    def get_schedule(self, schedule_id: str) -> Optional[Dict[str, Any]]:
        s = self._schedules.get(schedule_id)
        return copy.deepcopy(s) if s else None

    def list_local_schedules(self, chat_id: int) -> List[Dict[str, Any]]:
        cid = int(chat_id)
        out = [
            copy.deepcopy(self._schedules[sid])
            for sid in self._group_local_index.get(cid, [])
            if sid in self._schedules and self._schedules[sid].get("scope") == "GROUP"
        ]
        out.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        return out

    def list_global_schedules(self) -> List[Dict[str, Any]]:
        out = [
            copy.deepcopy(self._schedules[sid])
            for sid in self._global_ids
            if sid in self._schedules and self._schedules[sid].get("scope") == "GLOBAL"
        ]
        out.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)
        return out

    def get_schedule_states_for_schedule(self, schedule_id: str) -> List[Dict[str, Any]]:
        return [
            copy.deepcopy(st)
            for (sid, _), st in self._states.items()
            if sid == schedule_id
        ]

    def get_primary_group_state(self, schedule_id: str, chat_id: int) -> Optional[Dict[str, Any]]:
        st = self._states.get((schedule_id, int(chat_id)))
        return copy.deepcopy(st) if st else None

    def get_stats(self, include_global: bool = False, chat_id: Optional[int] = None) -> Dict[str, Any]:
        all_scheds = list(self._schedules.values())
        if not include_global:
            visible = [
                s for s in all_scheds
                if s.get("scope") == "GROUP" and (chat_id is None or int(s.get("chat_id") or 0) == int(chat_id))
            ]
        else:
            visible = all_scheds if chat_id is None else [
                s for s in all_scheds if int(s.get("chat_id") or 0) == int(chat_id)
            ]

        now = _utc_now()
        upcoming: List[Dict[str, Any]] = []
        visible_ids = {s["schedule_id"] for s in visible}
        for (sid, cid), st in self._states.items():
            if sid not in visible_ids:
                continue
            nxt = _ensure_utc(st.get("next_execution_at"))
            if nxt and nxt > now:
                upcoming.append({
                    "schedule_id": sid,
                    "schedule_name": self._schedules.get(sid, {}).get("name", sid),
                    "chat_id": cid,
                    "next_execution_at": nxt.isoformat(),
                })
        upcoming.sort(key=lambda x: x["next_execution_at"])

        return {
            "total_schedules": len(visible),
            "active_schedules": sum(1 for s in visible if s.get("active")),
            "paused_schedules": sum(1 for s in visible if not s.get("active")),
            "global_schedules": sum(1 for s in visible if s.get("scope") == "GLOBAL") if include_global else 0,
            "local_schedules": sum(1 for s in visible if s.get("scope") == "GROUP"),
            "messages_sent": self._stats["messages_sent"],
            "failed_executions": self._stats["failed_executions"],
            "keyword_triggers": self._stats["keyword_triggers"],
            "duration_triggers": self._stats["duration_triggers"],
            "rate_limit_waits": self._stats["rate_limit_waits"],
            "queue_dropped": self._stats["queue_dropped"],
            "in_flight_jobs": len(self._in_flight),
            "upcoming_executions": upcoming[:20],
        }

    async def get_recent_logs(
        self,
        schedule_id: Optional[str] = None,
        chat_id: Optional[int] = None,
        include_global: bool = False,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        logs = await DatabaseService.query_schedule_logs(schedule_id=schedule_id, chat_id=chat_id, limit=limit)
        if not logs:
            logs = [
                copy.deepcopy(x)
                for x in reversed(self._recent_logs)
                if (schedule_id is None or x.get("schedule_id") == schedule_id)
                and (chat_id is None or int(x.get("chat_id") or 0) == int(chat_id))
            ][:limit]
        if not include_global:
            allowed_local_ids = {
                s["schedule_id"] for s in self._schedules.values() if s.get("scope") == "GROUP"
            }
            logs = [x for x in logs if x.get("schedule_id") in allowed_local_ids]
        return logs

    # ------------------------------------------------------------------
    # Centralized Scheduler Loop
    # ------------------------------------------------------------------
    def _collect_due_jobs(self, now: datetime) -> Tuple[List[Tuple[str, int]], float]:
        due: List[Tuple[str, int]] = []
        soonest_sec = 5.0

        for sid, sched in list(self._schedules.items()):
            if not sched.get("active") or not sched.get("duration_enabled"):
                continue
            targets = self.resolve_target_groups(sched)
            for cid in targets:
                if (sid, cid) in self._running_jobs:
                    continue
                st = self._ensure_state(sid, cid, sched)
                if st.get("status") in ("suspended", "running"):
                    continue
                nxt = _ensure_utc(st.get("next_execution_at"))
                if nxt is None:
                    nxt = now + timedelta(seconds=self._compute_next_interval_sec(sched))
                    st["next_execution_at"] = nxt
                delta = (nxt - now).total_seconds()
                if delta <= 0:
                    due.append((sid, cid))
                elif delta < soonest_sec:
                    soonest_sec = delta
        return due, max(0.02, min(2.0, soonest_sec))

    async def _scheduler_loop(self) -> None:
        while self._running:
            try:
                self._wakeup.clear()
                now = _utc_now()
                due_jobs, sleep_sec = self._collect_due_jobs(now)
                for sid, cid in due_jobs:
                    self._spawn_job(self._run_duration_job(sid, cid), job_key=(sid, cid))
                if not due_jobs:
                    try:
                        await asyncio.wait_for(self._wakeup.wait(), timeout=sleep_sec)
                    except asyncio.TimeoutError:
                        pass
                else:
                    await asyncio.sleep(0)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.exception("Scheduler loop error: %s", e)
                await asyncio.sleep(1.0)

    def _spawn_job(self, coro: Coroutine[Any, Any, Any], job_key: Optional[Tuple[str, int]] = None) -> bool:
        if len(self._in_flight) >= self._max_in_flight:
            coro.close()
            self._stats["queue_dropped"] += 1
            return False
        task = asyncio.create_task(coro)
        self._in_flight.add(task)
        if job_key is not None:
            self._job_tasks.setdefault(job_key, set()).add(task)

        def _cleanup(t: asyncio.Task) -> None:
            self._in_flight.discard(t)
            if job_key is not None:
                bucket = self._job_tasks.get(job_key)
                if bucket:
                    bucket.discard(t)
                    if not bucket:
                        self._job_tasks.pop(job_key, None)

        task.add_done_callback(_cleanup)
        return True

    async def _run_duration_job(self, schedule_id: str, chat_id: int) -> None:
        jkey = (schedule_id, int(chat_id))
        if jkey in self._running_jobs:
            return
        sched = self._schedules.get(schedule_id)
        if not sched or not sched.get("active") or not sched.get("duration_enabled"):
            return
        st = self._ensure_state(schedule_id, chat_id, sched)
        now = _utc_now()
        nxt = _ensure_utc(st.get("next_execution_at"))
        if nxt and nxt > now:
            return
        # Pre-advance next_execution_at & mark running so the next loop tick won't re-queue while active
        self._running_jobs.add(jkey)
        interval_sec = self._compute_next_interval_sec(sched)
        st["next_execution_at"] = now + timedelta(seconds=interval_sec)

        reply_mid: Optional[int] = None
        reply_tid: Optional[int] = None
        if sched.get("auto_reply"):
            latest = self._latest_user_msg.get(int(chat_id))
            if latest:
                reply_mid, reply_tid, _ = latest

        try:
            await self.execute_delivery(
                schedule_id=schedule_id,
                chat_id=chat_id,
                trigger_type="DURATION",
                reply_to_message_id=reply_mid,
                message_thread_id=reply_tid,
            )
        finally:
            self._running_jobs.discard(jkey)

    # ------------------------------------------------------------------
    # Incoming Group Message Hook (Keyword Matching & Latest Reply Target)
    # ------------------------------------------------------------------
    async def on_incoming_group_message(self, message: Message, bot: Bot) -> None:
        """
        Sub-millisecond ingress hook for group messages:
        1. Tracks latest eligible non-bot user message ID for Auto-Reply duration triggers.
        2. Evaluates active keyword schedules applicable ONLY to message.chat.id.
        Never triggers on bot's own messages (prevents infinite self-trigger loops).
        """
        if not message or not message.chat or not message.from_user:
            return
        user = message.from_user
        bot_id = getattr(bot, "id", None)
        if user.is_bot or (bot_id and user.id == bot_id):
            return

        chat_id = int(message.chat.id)
        thread_id = getattr(message, "message_thread_id", None)
        self._latest_user_msg[chat_id] = (int(message.message_id), thread_id, time.monotonic())
        if len(self._latest_user_msg) > 2000:
            for k in list(self._latest_user_msg.keys())[:500]:
                self._latest_user_msg.pop(k, None)

        raw_text = message.text or message.caption or ""
        if not raw_text.strip():
            return

        # Candidate schedules strictly for this chat_id (O(1) local + O(1) global check)
        candidates: List[str] = list(self._group_local_index.get(chat_id, []))
        for sid in self._global_ids:
            if self._is_global_targeted(sid, chat_id):
                candidates.append(sid)

        if not candidates:
            return

        now = _utc_now()
        for sid in candidates:
            sched = self._schedules.get(sid)
            if not sched or not sched.get("active") or not sched.get("keywords_enabled"):
                continue

            ev_key = (sid, chat_id, int(message.message_id))
            if ev_key in self._recent_events:
                continue

            compiled = self._get_compiled_keywords(sched)
            if not compiled or not match_keywords(raw_text, sched.get("keywords", []), sched.get("keyword_match_mode", "contains"), compiled=compiled):
                continue

            st = self._ensure_state(sid, chat_id, sched)
            if st.get("status") == "suspended":
                continue

            cooldown = max(0, int(sched.get("keyword_cooldown_sec", 5) or 0))
            last_kw = _ensure_utc(st.get("last_keyword_execution_at"))
            if cooldown > 0 and last_kw and (now - last_kw).total_seconds() < cooldown:
                continue

            # Mark deduplicated & stamp cooldown BEFORE awaiting async delivery
            self._recent_events.append(ev_key)
            st["last_keyword_execution_at"] = now
            st["last_processed_event_key"] = f"{chat_id}:{message.message_id}"

            reply_mid = int(message.message_id) if sched.get("auto_reply") else None
            self._spawn_job(
                self.execute_delivery(
                    schedule_id=sid,
                    chat_id=chat_id,
                    trigger_type="KEYWORD",
                    reply_to_message_id=reply_mid,
                    message_thread_id=thread_id,
                    event_key=f"{chat_id}:{message.message_id}",
                ),
                job_key=(sid, chat_id),
            )

    async def _enforce_rate_limits(self, chat_id: int) -> None:
        """Enforces both global bot-wide rate limits and per-group sliding-window pacing."""
        if self._min_group_gap_sec > 0:
            last_m = self._group_last_send_mono.get(int(chat_id), 0.0)
            gap = time.monotonic() - last_m
            if gap < self._min_group_gap_sec:
                self._stats["rate_limit_waits"] += 1
                await asyncio.sleep(self._min_group_gap_sec - gap)

        grp_lim = self._group_limiters.get(int(chat_id))
        if grp_lim is None:
            if len(self._group_limiters) > 4000:
                for k in list(self._group_limiters.keys())[:1000]:
                    self._group_limiters.pop(k, None)
            grp_lim = _AsyncRateLimiter(self._group_limiter_max, 60.0)
            self._group_limiters[int(chat_id)] = grp_lim

        for _ in range(3):
            delay_g = self._global_limiter.reserve_delay()
            if delay_g <= 0:
                break
            self._stats["rate_limit_waits"] += 1
            await asyncio.sleep(min(delay_g, 2.0))

        for _ in range(2):
            delay_c = grp_lim.reserve_delay()
            if delay_c <= 0:
                break
            self._stats["rate_limit_waits"] += 1
            await asyncio.sleep(min(delay_c, 5.0))

    # ------------------------------------------------------------------
    # Message Delivery, Delete Previous, Retries, & Media File-ID Reuse
    # ------------------------------------------------------------------
    async def execute_delivery(
        self,
        schedule_id: str,
        chat_id: int,
        trigger_type: str = "DURATION",
        reply_to_message_id: Optional[int] = None,
        message_thread_id: Optional[int] = None,
        event_key: Optional[str] = None,
        bot_override: Optional[Bot] = None,
    ) -> Dict[str, Any]:
        t0 = time.monotonic()
        bot = bot_override or self._get_bot()
        if bot is None:
            return {"ok": False, "error": "Bot instance not ready", "message_ids": []}

        sched = self._schedules.get(schedule_id)
        if not sched:
            return {"ok": False, "error": "Schedule not found", "message_ids": []}
        if trigger_type != "TEST" and not sched.get("active"):
            return {"ok": False, "error": "Schedule paused", "message_ids": []}
        expected_version = int(sched.get("version", 1))

        lock = self._get_lock(schedule_id, chat_id)
        async with lock:
            sched = self._schedules.get(schedule_id)
            if not sched:
                return {"ok": False, "error": "Schedule deleted", "message_ids": []}
            if trigger_type != "TEST" and (not sched.get("active") or int(sched.get("version", 1)) != expected_version):
                return {"ok": False, "error": "Schedule invalidated or paused", "message_ids": []}

            now = _utc_now()
            # Run rate-limit spacing and MongoDB lock acquisition OUTSIDE _semaphore and IN PARALLEL
            # so slow DB RTTs or per-group sleeps never block unrelated schedules.
            if trigger_type == "TEST":
                await self._enforce_rate_limits(int(chat_id))
                lease_ok = True
            else:
                _, lease_ok = await asyncio.gather(
                    self._enforce_rate_limits(int(chat_id)),
                    DatabaseService.claim_schedule_state_lock(
                        schedule_id, chat_id, self._worker_id, now, now + timedelta(seconds=30)
                    ),
                )
            if not lease_ok and trigger_type != "TEST":
                return {"ok": False, "error": "Locked by peer worker", "message_ids": []}

            async with self._semaphore:
                # Re-validate after waiting on lock/rate limits
                sched = self._schedules.get(schedule_id)
                if not sched or (trigger_type != "TEST" and (not sched.get("active") or int(sched.get("version", 1)) != expected_version)):
                    return {"ok": False, "error": "Schedule invalidated before send", "message_ids": []}

                st = self._ensure_state(schedule_id, chat_id, sched)
                st["status"] = "running"

                # 1. Delete Previous message(s) sent by THIS schedule in THIS group (concurrently for albums)
                if sched.get("delete_previous") and st.get("prev_message_ids"):
                    old_ids = [int(mid) for mid in st["prev_message_ids"]]
                    if len(old_ids) == 1:
                        try:
                            await bot.delete_message(chat_id=int(chat_id), message_id=old_ids[0])
                        except Exception:
                            pass
                    elif old_ids:
                        await asyncio.gather(
                            *(bot.delete_message(chat_id=int(chat_id), message_id=mid) for mid in old_ids),
                            return_exceptions=True,
                        )
                    st["prev_message_ids"] = []

                # 2. Deliver configured message with bounded FloodWait/network retries
                sent_ids: List[int] = []
                err_msg: Optional[str] = None
                retries_used = 0
                permanent_suspend = False

                for attempt in range(3):
                    cur_s = self._schedules.get(schedule_id)
                    if not cur_s or (trigger_type != "TEST" and (not cur_s.get("active") or int(cur_s.get("version", 1)) != expected_version)):
                        err_msg = "Cancelled or updated mid-execution"
                        break
                    try:
                        sent_ids = await self._send_payload(
                            bot=bot,
                            chat_id=int(chat_id),
                            sched=cur_s,
                            reply_to_message_id=reply_to_message_id if cur_s.get("auto_reply") else None,
                            message_thread_id=message_thread_id if cur_s.get("auto_reply") else None,
                        )
                        err_msg = None
                        break
                    except TelegramRetryAfter as rf:
                        retries_used += 1
                        wait_s = min(float(getattr(rf, "retry_after", 2) or 2) + 0.5, 30.0)
                        await asyncio.sleep(wait_s)
                        err_msg = f"FloodWait ({rf.retry_after}s)"
                    except TelegramNetworkError as ne:
                        retries_used += 1
                        err_msg = f"Network error: {ne}"
                        await asyncio.sleep(min(2 ** attempt, 8))
                    except TelegramForbiddenError as fe:
                        err_msg = f"Forbidden / Bot removed or restricted: {fe}"
                        permanent_suspend = True
                        break
                    except TelegramBadRequest as be:
                        low = str(be).lower()
                        # Reply target deleted or thread invalid -> retry cleanly without reply
                        if reply_to_message_id and ("reply" in low or "replied" in low or "thread" in low or "not found" in low):
                            reply_to_message_id = None
                            message_thread_id = None
                            retries_used += 1
                            continue
                        err_msg = f"Telegram BadRequest: {be}"
                        if "chat not found" in low or "not enough rights" in low or "kicked" in low:
                            permanent_suspend = True
                        break
                    except Exception as ex:
                        err_msg = str(ex)
                        break

                self._group_last_send_mono[int(chat_id)] = time.monotonic()
                exec_ms = int((time.monotonic() - t0) * 1000)
                finished_at = _utc_now()

                if sent_ids and err_msg is None:
                    if cur_s.get("pin_message"):
                        target_mid = int(sent_ids[0])
                        del_pin_notif = bool(cur_s.get("delete_pin_notif", False))
                        pinned_via_mtproto = False
                        notif_mid: Optional[int] = None

                        if del_pin_notif:
                            pair = (int(chat_id), target_mid)
                            if pair not in self._pin_cleanup_targets:
                                self._pin_cleanup_targets.append(pair)
                            if self._mtproto_client is not None and getattr(self._mtproto_client, "is_configured", False):
                                try:
                                    pinned_via_mtproto, notif_mid = await self._mtproto_client.pin_message_extract_notif(
                                        chat_id=int(chat_id),
                                        message_id=target_mid,
                                        aiogram_bot=bot,
                                    )
                                except Exception:
                                    pinned_via_mtproto = False
                                    notif_mid = None

                        if pinned_via_mtproto:
                            if del_pin_notif and notif_mid:
                                try:
                                    await bot.delete_message(chat_id=int(chat_id), message_id=int(notif_mid))
                                    try:
                                        self._pin_cleanup_targets.remove((int(chat_id), target_mid))
                                    except ValueError:
                                        pass
                                except Exception as dne:
                                    logger.debug("Failed deleting pin notification %s in chat %s: %s", notif_mid, chat_id, dne)
                        else:
                            try:
                                await bot.pin_chat_message(
                                    chat_id=int(chat_id),
                                    message_id=target_mid,
                                    disable_notification=True,
                                )
                            except Exception as pe:
                                logger.warning(
                                    "Scheduler pin failed in chat %s for schedule %s (missing pin rights?): %s",
                                    chat_id, schedule_id, pe,
                                )
                    st["prev_message_ids"] = sent_ids
                    st["last_execution_at"] = finished_at
                    st["status"] = "ok"
                    st["retry_count"] = 0
                    st["last_error"] = None
                    if trigger_type == "DURATION":
                        # Preserve pre-scheduled next_execution_at when still in the future (eliminates send-time drift);
                        # only compute fresh interval if missing or send took longer than the interval.
                        cur_nxt = _ensure_utc(st.get("next_execution_at"))
                        if cur_nxt is None or cur_nxt <= finished_at:
                            st["next_execution_at"] = finished_at + timedelta(seconds=self._compute_next_interval_sec(sched))
                        self._stats["duration_triggers"] += 1
                        self._wakeup.set()
                    elif trigger_type == "KEYWORD":
                        self._stats["keyword_triggers"] += 1
                    self._stats["messages_sent"] += 1
                    result_str = "success"
                else:
                    st["status"] = "suspended" if permanent_suspend else "error"
                    st["retry_count"] = int(st.get("retry_count", 0)) + 1
                    st["last_error"] = err_msg or "Unknown error"
                    if permanent_suspend:
                        st["next_execution_at"] = None
                    self._stats["failed_executions"] += 1
                    result_str = "failed"

                st["lock_owner"] = None
                st["lock_expires_at"] = None
                if event_key:
                    st["last_processed_event_key"] = event_key
                if schedule_id in self._schedules:
                    DatabaseService.upsert_schedule_state_background(st)

                log_doc = ScheduleExecutionLogModel(
                    schedule_id=schedule_id,
                    chat_id=int(chat_id),
                    trigger_type=trigger_type if trigger_type in ("DURATION", "KEYWORD", "TEST") else "DURATION",
                    executed_at=finished_at,
                    message_ids=sent_ids,
                    result=result_str,
                    error=err_msg,
                    retry_count=retries_used,
                    duration_ms=exec_ms,
                ).model_dump()
                self._recent_logs.append(log_doc)
                DatabaseService.insert_schedule_log_background(log_doc)

                return {
                    "ok": result_str == "success",
                    "message_ids": sent_ids,
                    "error": err_msg,
                    "duration_ms": exec_ms,
                }

    async def _send_payload(
        self,
        bot: Bot,
        chat_id: int,
        sched: Dict[str, Any],
        reply_to_message_id: Optional[int] = None,
        message_thread_id: Optional[int] = None,
    ) -> List[int]:
        """Sends any supported message format and returns list of created Telegram message IDs."""
        msg_spec = sched.get("message") or {}
        m_type = str(msg_spec.get("msg_type", "text")).lower()
        text_body = msg_spec.get("text") or ""
        caption = msg_spec.get("caption") or ""
        disable_preview = bool(msg_spec.get("disable_web_page_preview", False))
        kb = build_aiogram_keyboard(msg_spec.get("buttons") or [])

        common: Dict[str, Any] = {"chat_id": chat_id}
        if reply_to_message_id:
            common["reply_to_message_id"] = int(reply_to_message_id)
        if message_thread_id:
            common["message_thread_id"] = int(message_thread_id)

        sent_ids: List[int] = []

        if m_type == "media_group":
            raw_items = list(msg_spec.get("media_items") or [])[:10]
            media_objs = []
            for idx, item in enumerate(raw_items):
                media_ref = item.get("file_id") or item.get("url")
                if not media_ref:
                    continue
                cap = (item.get("caption") or (caption if idx == 0 else "")) or None
                i_type = item.get("type", "photo")
                cls_map = {
                    "photo": InputMediaPhoto,
                    "video": InputMediaVideo,
                    "audio": InputMediaAudio,
                    "document": InputMediaDocument,
                }
                media_cls = cls_map.get(i_type, InputMediaPhoto)
                kw: Dict[str, Any] = {"media": media_ref}
                if cap:
                    kw["caption"] = cap
                    kw["parse_mode"] = ParseMode.HTML
                media_objs.append(media_cls(**kw))

            if not media_objs:
                raise ValueError("Media group has no valid items")

            album_msgs = await bot.send_media_group(media=media_objs, **common)
            for idx, m in enumerate(album_msgs or []):
                if getattr(m, "message_id", None):
                    sent_ids.append(int(m.message_id))
                if idx < len(raw_items) and not raw_items[idx].get("file_id"):
                    fid = _extract_sent_file_id(m, raw_items[idx].get("type", "photo"))
                    if fid:
                        raw_items[idx]["file_id"] = fid
                        DatabaseService.upsert_message_schedule_background(sched)

            if kb and msg_spec.get("separate_buttons_for_album", True):
                follow_txt = text_body.strip() or "🔗"
                try:
                    btn_msg = await bot.send_message(
                        chat_id=chat_id,
                        text=follow_txt,
                        reply_markup=kb,
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=disable_preview,
                        message_thread_id=common.get("message_thread_id"),
                    )
                except TelegramBadRequest as kb_err:
                    if "style" in str(kb_err).lower():
                        kb = build_aiogram_keyboard(msg_spec.get("buttons") or [], force_default_style=True)
                    btn_msg = await bot.send_message(
                        chat_id=chat_id,
                        text=re.sub(r"<[^>]+>", "", follow_txt),
                        reply_markup=kb,
                        disable_web_page_preview=disable_preview,
                        message_thread_id=common.get("message_thread_id"),
                    )
                if getattr(btn_msg, "message_id", None):
                    sent_ids.append(int(btn_msg.message_id))
            return sent_ids

        if m_type == "text":
            try:
                sent = await bot.send_message(
                    text=text_body or " ",
                    parse_mode=ParseMode.HTML,
                    reply_markup=kb,
                    disable_web_page_preview=disable_preview,
                    **common,
                )
            except TelegramBadRequest as be:
                if "style" in str(be).lower():
                    kb = build_aiogram_keyboard(msg_spec.get("buttons") or [], force_default_style=True)
                    sent = await bot.send_message(
                        text=text_body or " ",
                        parse_mode=ParseMode.HTML,
                        reply_markup=kb,
                        disable_web_page_preview=disable_preview,
                        **common,
                    )
                elif "parse entities" in str(be).lower() or "can't parse" in str(be).lower():
                    sent = await bot.send_message(
                        text=re.sub(r"<[^>]+>", "", text_body) or " ",
                        parse_mode=None,
                        reply_markup=kb,
                        disable_web_page_preview=disable_preview,
                        **common,
                    )
                else:
                    raise
            if getattr(sent, "message_id", None):
                sent_ids.append(int(sent.message_id))
            return sent_ids

        # Single media (photo, video, animation, audio, document) - reuse file_id whenever available
        media_ref = msg_spec.get("media_file_id") or msg_spec.get("media_url")
        if not media_ref:
            raise ValueError(f"Missing media reference for type '{m_type}'")

        sender_map = {
            "photo": (bot.send_photo, "photo"),
            "video": (bot.send_video, "video"),
            "animation": (bot.send_animation, "animation"),
            "audio": (bot.send_audio, "audio"),
            "document": (bot.send_document, "document"),
        }
        send_fn, arg_name = sender_map.get(m_type, (bot.send_document, "document"))
        kw: Dict[str, Any] = {arg_name: media_ref, **common}
        if caption:
            kw["caption"] = caption
            kw["parse_mode"] = ParseMode.HTML
        if kb:
            kw["reply_markup"] = kb

        try:
            sent = await send_fn(**kw)
        except TelegramBadRequest as be:
            if "style" in str(be).lower() and kb is not None:
                kw["reply_markup"] = build_aiogram_keyboard(msg_spec.get("buttons") or [], force_default_style=True)
                sent = await send_fn(**kw)
            elif caption and ("parse entities" in str(be).lower() or "can't parse" in str(be).lower()):
                kw["caption"] = re.sub(r"<[^>]+>", "", caption)
                kw["parse_mode"] = None
                sent = await send_fn(**kw)
            else:
                raise

        if getattr(sent, "message_id", None):
            sent_ids.append(int(sent.message_id))
        if not msg_spec.get("media_file_id"):
            fid = _extract_sent_file_id(sent, m_type)
            if fid:
                msg_spec["media_file_id"] = fid
                DatabaseService.upsert_message_schedule_background(sched)
        return sent_ids

    async def send_preview(
        self,
        bot: Bot,
        target_chat_id: int,
        sched: Dict[str, Any],
    ) -> List[int]:
        """Renders an immediate preview of a schedule draft/record directly in target_chat_id."""
        return await self._send_payload(bot=bot, chat_id=int(target_chat_id), sched=sched)
