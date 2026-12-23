"""
Authenticated REST API for the Advanced Message Scheduling System.
Enforces token authentication, role-based access (Owner vs Group Admin),
strict GLOBAL schedule isolation, rate limiting, input sanitization, and secure media handling.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from collections import deque
from pathlib import Path
from typing import Any, Awaitable, Callable, Deque, Dict, List, Optional, Tuple

from aiohttp import web
from aiogram import Bot
from aiogram.types import BufferedInputFile

from .engine import MessageSchedulerEngine, _extract_sent_file_id
from .models import MessageScheduleModel, sanitize_schedule_for_group_admin

MAX_MEDIA_UPLOAD_BYTES = 20 * 1024 * 1024  # 20 MB cap to protect Render RAM
ALLOWED_MEDIA_TYPES = frozenset({"photo", "video", "animation", "audio", "document"})
_BLOCKED_DOC_EXTENSIONS = frozenset({
    ".exe", ".bat", ".cmd", ".ps1", ".sh", ".msi", ".dll", ".vbs", ".js", ".mjs", ".html", ".htm", ".svg", ".scr"
})


def _validate_media_payload(media_type: str, filename: str, data: bytes) -> Optional[str]:
    """Validates actual media header signatures and blocks unsafe executables/scripts."""
    if not data:
        return "Empty media payload."
    ext = Path(filename or "").suffix.lower()
    head = data[:64]
    head_low = head.lstrip().lower()

    if ext in _BLOCKED_DOC_EXTENSIONS:
        return f"Blocked unsafe file extension: {ext}"
    if head_low.startswith((b"<script", b"<!doctype html", b"<html", b"<svg")) or head[:2] == b"MZ" or head[:4] == b"\x7fELF":
        return "Rejected executable or active HTML/script payload."

    if media_type == "photo":
        is_jpg = data.startswith(b"\xff\xd8\xff")
        is_png = data.startswith(b"\x89PNG\r\n\x1a\n")
        is_webp = len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
        is_bmp = data.startswith(b"BM")
        if not (is_jpg or is_png or is_webp or is_bmp):
            return "Invalid photo format (expected JPEG, PNG, WEBP, or BMP)."
    elif media_type == "animation":
        is_gif = data.startswith((b"GIF87a", b"GIF89a"))
        is_mp4 = len(data) >= 12 and data[4:8] == b"ftyp"
        if not (is_gif or is_mp4):
            return "Invalid animation/GIF format (expected GIF or MP4)."
    elif media_type == "video":
        is_mp4 = len(data) >= 12 and data[4:8] == b"ftyp"
        is_mkv = data.startswith(b"\x1a\x45\xdf\xa3")
        is_avi = len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"AVI "
        if not (is_mp4 or is_mkv or is_avi):
            return "Invalid video format (expected MP4/MOV, WEBM/MKV, or AVI)."
    elif media_type == "audio":
        is_id3 = data.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"))
        is_ogg = data.startswith(b"OggS")
        is_flac = data.startswith(b"fLaC")
        is_wav = len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"
        is_m4a = len(data) >= 12 and data[4:8] == b"ftyp"
        if not (is_id3 or is_ogg or is_flac or is_wav or is_m4a):
            return "Invalid audio format (expected MP3, OGG, FLAC, WAV, or M4A)."
    return None


class DashboardAuthManager:
    """Stateless HMAC-SHA256 bearer token manager for Dashboard Owner & Group Admins."""

    def __init__(self) -> None:
        self._ephemeral_secret = secrets.token_hex(32)
        self._revoked_jtis: Dict[str, int] = {}

    def is_secret_configured(self) -> bool:
        return bool((os.getenv("DASHBOARD_ADMIN_SECRET") or "").strip())

    def _get_signing_key(self) -> bytes:
        # Derive signing key from DASHBOARD_ADMIN_SECRET (never expose raw secret/BOT_TOKEN)
        raw = (os.getenv("DASHBOARD_ADMIN_SECRET") or "").strip() or self._ephemeral_secret
        return hashlib.sha256(f"mgr-sched-auth:{raw}".encode("utf-8")).digest()

    def get_admin_secret(self) -> Tuple[str, bool]:
        env_secret = (os.getenv("DASHBOARD_ADMIN_SECRET") or "").strip()
        if env_secret:
            return env_secret, True
        return "", False

    def verify_owner_password(self, candidate: str) -> bool:
        expected, configured = self.get_admin_secret()
        if not configured or not candidate or not expected:
            return False
        return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))

    def issue_token(self, role: str, uid: int = 0, ttl_seconds: int = 86400) -> str:
        payload = {
            "r": "owner" if role == "owner" else "group_admin",
            "u": int(uid),
            "jti": secrets.token_hex(8),
            "exp": int(time.time()) + int(ttl_seconds),
        }
        body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii").rstrip("=")
        sig = hmac.new(self._get_signing_key(), body.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{body}.{sig}"

    def revoke_token(self, token: str) -> None:
        info = self.verify_token(token)
        if not info or not info.get("jti"):
            return
        now_i = int(time.time())
        if len(self._revoked_jtis) > 2000:
            for k in [k for k, exp in list(self._revoked_jtis.items()) if exp < now_i]:
                self._revoked_jtis.pop(k, None)
            if len(self._revoked_jtis) > 2000:
                for k in list(self._revoked_jtis.keys())[:500]:
                    self._revoked_jtis.pop(k, None)
        self._revoked_jtis[str(info["jti"])] = int(info.get("exp") or now_i + 86400)

    def verify_token(self, token: str) -> Optional[Dict[str, Any]]:
        if not token or "." not in token or not self.is_secret_configured():
            return None
        try:
            body, sig = token.split(".", 1)
            expected_sig = hmac.new(self._get_signing_key(), body.encode("ascii"), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(sig, expected_sig):
                return None
            padded = body + "=" * (-len(body) % 4)
            payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
            exp = int(payload.get("exp", 0))
            if exp < int(time.time()):
                return None
            jti = str(payload.get("jti") or "")
            if jti and jti in self._revoked_jtis:
                return None
            role = payload.get("r")
            if role not in ("owner", "group_admin"):
                return None
            return {"role": role, "uid": int(payload.get("u", 0)), "jti": jti, "exp": exp}
        except Exception:
            return None


class SlidingRateLimiter:
    """Bounded per-key sliding-window rate limiter."""

    def __init__(self, max_requests: int = 90, window_seconds: float = 60.0) -> None:
        self._max = max_requests
        self._win = window_seconds
        self._hits: Dict[str, Deque[float]] = {}

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        if len(self._hits) > 2000:
            for k in list(self._hits.keys())[:500]:
                self._hits.pop(k, None)
        dq = self._hits.setdefault(key, deque())
        while dq and (now - dq[0]) > self._win:
            dq.popleft()
        if len(dq) >= self._max:
            return False
        dq.append(now)
        return True


def _json_default(obj: Any) -> Any:
    if hasattr(obj, "isoformat"):
        return obj.isoformat()
    return str(obj)


def register_scheduler_routes(
    app: web.Application,
    engine: MessageSchedulerEngine,
    bot_provider: Callable[[], Optional[Bot]],
    groups_snapshot_provider: Callable[[Optional[Bot]], Awaitable[List[Dict[str, Any]]]],
    local_admin_checker: Callable[[Bot, int, int], Awaitable[bool]],
    cors_headers: Dict[str, str],
    bandwidth_cb: Optional[Callable[[int], None]] = None,
) -> DashboardAuthManager:
    """Registers all /api/auth/* and /api/scheduler/* endpoints onto the aiohttp app."""
    auth_mgr = DashboardAuthManager()
    api_limiter = SlidingRateLimiter(max_requests=120, window_seconds=60.0)
    login_limiter = SlidingRateLimiter(max_requests=10, window_seconds=60.0)
    failed_ip_limiter = SlidingRateLimiter(max_requests=5, window_seconds=300.0)
    failed_global_limiter = SlidingRateLimiter(max_requests=30, window_seconds=60.0)

    def _resp(payload: Any, status: int = 200) -> web.Response:
        txt = json.dumps(payload, default=_json_default)
        r = web.Response(text=txt, status=status, content_type="application/json", headers=cors_headers)
        if bandwidth_cb and r.body is not None:
            bandwidth_cb(len(r.body) + 150)
        return r

    def _client_key(request: web.Request) -> str:
        return request.headers.get("X-Forwarded-For", "").split(",")[0].strip() or (request.remote or "local")

    def _extract_raw_token(request: web.Request) -> str:
        hdr = request.headers.get("Authorization", "")
        token = ""
        if hdr.lower().startswith("bearer "):
            token = hdr[7:].strip()
        if not token:
            token = (request.headers.get("X-Dashboard-Token") or "").strip()
        return token

    def _extract_session(request: web.Request) -> Optional[Dict[str, Any]]:
        token = _extract_raw_token(request)
        if not token:
            return None
        return auth_mgr.verify_token(token)

    async def _require_auth(request: web.Request) -> Tuple[Optional[Dict[str, Any]], Optional[web.Response]]:
        if not api_limiter.allow(_client_key(request)):
            return None, _resp({"status": "error", "message": "Rate limit exceeded. Try again shortly."}, status=429)
        sess = _extract_session(request)
        if not sess:
            return None, _resp({"status": "error", "message": "Authentication required."}, status=401)
        return sess, None

    async def _authorize_schedule_access(
        sess: Dict[str, Any],
        sched: Optional[Dict[str, Any]],
    ) -> Tuple[bool, Optional[web.Response]]:
        if not sched:
            return False, _resp({"status": "error", "message": "Schedule not found."}, status=404)
        if sess["role"] == "owner":
            return True, None
        # Non-owner NEVER sees or touches GLOBAL schedules
        local_only = sanitize_schedule_for_group_admin(sched, int(sched.get("chat_id") or 0))
        if not local_only:
            return False, _resp({"status": "error", "message": "Forbidden: global schedules require dashboard owner."}, status=403)
        bot = bot_provider()
        if not bot:
            return False, _resp({"status": "error", "message": "Bot unavailable."}, status=503)
        ok = await local_admin_checker(bot, int(local_only["chat_id"]), int(sess["uid"]))
        if not ok:
            return False, _resp({"status": "error", "message": "Forbidden: not an authorized administrator for this group."}, status=403)
        return True, None

    async def options_handler(request: web.Request) -> web.Response:
        return web.Response(status=200, headers=cors_headers)

    async def login_handler(request: web.Request) -> web.Response:
        if not auth_mgr.is_secret_configured():
            return _resp({"status": "error", "message": "Dashboard authentication not configured (missing DASHBOARD_ADMIN_SECRET)."}, status=503)
        ckey = _client_key(request)
        if not login_limiter.allow(ckey):
            return _resp({"status": "error", "message": "Too many login attempts."}, status=429)
        try:
            body = await request.json()
        except Exception:
            return _resp({"status": "error", "message": "Invalid JSON."}, status=400)
        if not isinstance(body, dict):
            return _resp({"status": "error", "message": "Invalid JSON payload."}, status=400)
        pwd = str(body.get("password") or "")
        if not auth_mgr.verify_owner_password(pwd):
            if not failed_ip_limiter.allow(ckey) or not failed_global_limiter.allow("global"):
                return _resp({"status": "error", "message": "Too many failed login attempts. Try again later."}, status=429)
            return _resp({"status": "error", "message": "Invalid dashboard password."}, status=401)
        tok = auth_mgr.issue_token("owner", uid=0)
        return _resp({"status": "ok", "token": tok, "role": "owner", "expires_in": 86400})

    async def logout_handler(request: web.Request) -> web.Response:
        tok = _extract_raw_token(request)
        if tok:
            auth_mgr.revoke_token(tok)
        return _resp({"status": "ok"})

    async def me_handler(request: web.Request) -> web.Response:
        sess, err = await _require_auth(request)
        if err:
            return err
        return _resp({"status": "ok", "role": sess["role"], "uid": sess["uid"]})

    async def stats_handler(request: web.Request) -> web.Response:
        sess, err = await _require_auth(request)
        if err:
            return err
        is_owner = sess["role"] == "owner"
        chat_id_param = request.query.get("chat_id")
        cid: Optional[int] = None
        if chat_id_param:
            try:
                cid = int(chat_id_param)
            except ValueError:
                return _resp({"status": "error", "message": "Invalid chat_id."}, status=400)
        if not is_owner:
            if cid is None:
                return _resp({"status": "error", "message": "chat_id required for group admin."}, status=400)
            bot = bot_provider()
            if not bot or not await local_admin_checker(bot, cid, int(sess["uid"])):
                return _resp({"status": "error", "message": "Forbidden."}, status=403)
        stats = engine.get_stats(include_global=is_owner, chat_id=cid)
        return _resp({"status": "ok", "stats": stats})

    async def groups_handler(request: web.Request) -> web.Response:
        sess, err = await _require_auth(request)
        if err:
            return err
        bot = bot_provider()
        raw_groups = await groups_snapshot_provider(bot)
        query_s = (request.query.get("q") or "").strip().lower()
        out: List[Dict[str, Any]] = []
        for g in raw_groups:
            cid = int(g["chat_id"])
            if sess["role"] != "owner":
                if not bot or not await local_admin_checker(bot, cid, int(sess["uid"])):
                    continue
            if query_s:
                if query_s not in str(g.get("chat_title") or "").lower() and query_s not in str(cid):
                    continue
            local_scheds = engine.list_local_schedules(cid)
            out.append({
                **g,
                "active_local_count": sum(1 for x in local_scheds if x.get("active")),
                "paused_local_count": sum(1 for x in local_scheds if not x.get("active")),
                "total_local_count": len(local_scheds),
            })
        return _resp({"status": "ok", "groups": out})

    async def list_schedules_handler(request: web.Request) -> web.Response:
        sess, err = await _require_auth(request)
        if err:
            return err
        scope = (request.query.get("scope") or "").strip().upper()
        chat_id_param = request.query.get("chat_id")

        if scope == "GLOBAL":
            if sess["role"] != "owner":
                return _resp({"status": "error", "message": "Forbidden: global schedules require dashboard owner."}, status=403)
            scheds = engine.list_global_schedules()
            enriched = []
            for s in scheds:
                states = engine.get_schedule_states_for_schedule(s["schedule_id"])
                enriched.append({**s, "states": states, "target_count": len(engine.resolve_target_groups(s))})
            return _resp({"status": "ok", "schedules": enriched})

        if chat_id_param is not None:
            try:
                cid = int(chat_id_param)
            except ValueError:
                return _resp({"status": "error", "message": "Invalid chat_id."}, status=400)
            if sess["role"] != "owner":
                bot = bot_provider()
                if not bot or not await local_admin_checker(bot, cid, int(sess["uid"])):
                    return _resp({"status": "error", "message": "Forbidden."}, status=403)
            scheds = engine.list_local_schedules(cid)
            enriched = [
                {**s, "state": engine.get_primary_group_state(s["schedule_id"], cid)}
                for s in scheds
            ]
            return _resp({"status": "ok", "schedules": enriched})

        if sess["role"] != "owner":
            return _resp({"status": "error", "message": "chat_id required."}, status=400)
        # Owner listing all schedules
        all_g = [{**s, "states": engine.get_schedule_states_for_schedule(s["schedule_id"])} for s in engine.list_global_schedules()]
        return _resp({"status": "ok", "schedules": all_g})

    async def create_schedule_handler(request: web.Request) -> web.Response:
        sess, err = await _require_auth(request)
        if err:
            return err
        try:
            body = await request.json()
        except Exception:
            return _resp({"status": "error", "message": "Invalid JSON."}, status=400)
        if not isinstance(body, dict):
            return _resp({"status": "error", "message": "Expected JSON object."}, status=400)

        scope = str(body.get("scope") or "GROUP").upper()
        if scope == "GLOBAL":
            if sess["role"] != "owner":
                return _resp({"status": "error", "message": "Forbidden: only dashboard owner may create global schedules."}, status=403)
        else:
            try:
                cid = int(body.get("chat_id") or 0)
            except (TypeError, ValueError):
                return _resp({"status": "error", "message": "Valid chat_id is required."}, status=400)
            if cid >= 0:
                return _resp({"status": "error", "message": "Group chat_id must be negative."}, status=400)
            if sess["role"] != "owner":
                bot = bot_provider()
                if not bot or not await local_admin_checker(bot, cid, int(sess["uid"])):
                    return _resp({"status": "error", "message": "Forbidden."}, status=403)

        body["creator_id"] = int(sess["uid"])
        try:
            created = await engine.create_schedule(body)
        except Exception as ve:
            return _resp({"status": "error", "message": f"Validation error: {ve}"}, status=400)
        return _resp({"status": "ok", "schedule": created}, status=201)

    async def get_schedule_handler(request: web.Request) -> web.Response:
        sess, err = await _require_auth(request)
        if err:
            return err
        sid = request.match_info["schedule_id"]
        sched = engine.get_schedule(sid)
        allowed, auth_err = await _authorize_schedule_access(sess, sched)
        if not allowed:
            return auth_err  # type: ignore
        states = engine.get_schedule_states_for_schedule(sid)
        return _resp({"status": "ok", "schedule": sched, "states": states})

    async def update_schedule_handler(request: web.Request) -> web.Response:
        sess, err = await _require_auth(request)
        if err:
            return err
        sid = request.match_info["schedule_id"]
        sched = engine.get_schedule(sid)
        allowed, auth_err = await _authorize_schedule_access(sess, sched)
        if not allowed:
            return auth_err  # type: ignore
        try:
            body = await request.json()
        except Exception:
            return _resp({"status": "error", "message": "Invalid JSON."}, status=400)
        if not isinstance(body, dict):
            return _resp({"status": "error", "message": "Expected JSON object."}, status=400)
        # Never allow elevating a GROUP schedule to GLOBAL unless owner
        if sess["role"] != "owner":
            body["scope"] = "GROUP"
            body["chat_id"] = sched["chat_id"]  # type: ignore
        try:
            updated = await engine.update_schedule(sid, body, reset_timers=True)
        except Exception as ve:
            return _resp({"status": "error", "message": f"Validation error: {ve}"}, status=400)
        return _resp({"status": "ok", "schedule": updated})

    async def delete_schedule_handler(request: web.Request) -> web.Response:
        sess, err = await _require_auth(request)
        if err:
            return err
        sid = request.match_info["schedule_id"]
        sched = engine.get_schedule(sid)
        allowed, auth_err = await _authorize_schedule_access(sess, sched)
        if not allowed:
            return auth_err  # type: ignore
        await engine.delete_schedule(sid)
        return _resp({"status": "ok", "deleted": sid})

    async def pause_resume_handler(request: web.Request, active: bool) -> web.Response:
        sess, err = await _require_auth(request)
        if err:
            return err
        sid = request.match_info["schedule_id"]
        sched = engine.get_schedule(sid)
        allowed, auth_err = await _authorize_schedule_access(sess, sched)
        if not allowed:
            return auth_err  # type: ignore
        updated = await engine.set_schedule_active(sid, active)
        return _resp({"status": "ok", "schedule": updated})

    async def preview_or_test_handler(request: web.Request, is_test: bool) -> web.Response:
        sess, err = await _require_auth(request)
        if err:
            return err
        sid = request.match_info["schedule_id"]
        sched = engine.get_schedule(sid)
        allowed, auth_err = await _authorize_schedule_access(sess, sched)
        if not allowed:
            return auth_err  # type: ignore
        bot = bot_provider()
        if not bot:
            return _resp({"status": "error", "message": "Bot is offline."}, status=503)

        try:
            body = await request.json()
        except Exception:
            body = {}

        if is_test:
            target_cid = body.get("chat_id")
            if target_cid is None:
                targets = engine.resolve_target_groups(sched)  # type: ignore
                if not targets:
                    return _resp({"status": "error", "message": "No target group resolved for test."}, status=400)
                target_cid = targets[0]
            else:
                try:
                    target_cid = int(target_cid)
                except (TypeError, ValueError):
                    return _resp({"status": "error", "message": "Invalid chat_id."}, status=400)
            if sess["role"] != "owner" and int(sched["chat_id"]) != target_cid:  # type: ignore
                return _resp({"status": "error", "message": "Forbidden."}, status=403)
            res = await engine.execute_delivery(sid, target_cid, trigger_type="TEST", bot_override=bot)
            return _resp({"status": "ok" if res["ok"] else "error", **res}, status=200 if res["ok"] else 500)

        # Preview returns sanitized rendered preview data + optional live Telegram send if target_chat_id provided
        target_cid = body.get("target_chat_id")
        if target_cid is not None:
            try:
                target_int = int(target_cid)
            except (TypeError, ValueError):
                return _resp({"status": "error", "message": "Invalid target_chat_id."}, status=400)
            if sess["role"] != "owner" and int(sched["chat_id"]) != target_int:  # type: ignore
                return _resp({"status": "error", "message": "Forbidden."}, status=403)
            try:
                mids = await engine.send_preview(bot, target_int, sched)  # type: ignore
                return _resp({"status": "ok", "message_ids": mids})
            except Exception as ex:
                return _resp({"status": "error", "message": f"Preview delivery failed: {ex}"}, status=500)
        return _resp({"status": "ok", "preview": sched["message"]})  # type: ignore

    async def logs_handler(request: web.Request) -> web.Response:
        sess, err = await _require_auth(request)
        if err:
            return err
        sid = request.match_info.get("schedule_id")
        is_owner = sess["role"] == "owner"
        if sid and sid != "all":
            sched = engine.get_schedule(sid)
            allowed, auth_err = await _authorize_schedule_access(sess, sched)
            if not allowed:
                return auth_err  # type: ignore
            logs = await engine.get_recent_logs(schedule_id=sid, include_global=is_owner, limit=80)
            return _resp({"status": "ok", "logs": logs})
        cid_p = request.query.get("chat_id")
        cid: Optional[int] = None
        if cid_p is not None and str(cid_p).strip():
            try:
                cid = int(cid_p)
            except ValueError:
                return _resp({"status": "error", "message": "Invalid chat_id."}, status=400)
        if not is_owner:
            if cid is None:
                return _resp({"status": "error", "message": "chat_id required."}, status=400)
            bot = bot_provider()
            if not bot or not await local_admin_checker(bot, cid, int(sess["uid"])):
                return _resp({"status": "error", "message": "Forbidden."}, status=403)
        logs = await engine.get_recent_logs(chat_id=cid, include_global=is_owner, limit=80)
        return _resp({"status": "ok", "logs": logs})

    async def upload_media_handler(request: web.Request) -> web.Response:
        sess, err = await _require_auth(request)
        if err:
            return err
        bot = bot_provider()
        if not bot:
            return _resp({"status": "error", "message": "Bot is offline."}, status=503)

        # Strictly require dedicated private staging chat ID (NEVER fall back to live connected groups)
        env_stage = (os.getenv("SCHEDULER_MEDIA_STAGE_CHAT_ID") or "").strip()
        if not env_stage or not env_stage.lstrip("-").isdigit() or int(env_stage) == 0:
            return _resp(
                {"status": "error", "message": "Media staging is not configured. Set private SCHEDULER_MEDIA_STAGE_CHAT_ID on the server."},
                status=503,
            )
        stage_chat_id = int(env_stage)

        try:
            reader = await request.multipart()
        except Exception:
            return _resp({"status": "error", "message": "Multipart form-data required."}, status=400)

        media_type = "photo"
        file_bytes: Optional[bytes] = None
        filename = "upload.bin"

        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "media_type":
                val = (await part.text()).strip().lower()
                if val in ALLOWED_MEDIA_TYPES:
                    media_type = val
            elif part.name == "file":
                filename = Path(part.filename or "upload.bin").name[:120]
                buf = bytearray()
                while True:
                    chunk = await part.read_chunk(65536)
                    if not chunk:
                        break
                    if len(buf) + len(chunk) > MAX_MEDIA_UPLOAD_BYTES:
                        buf.clear()
                        return _resp({"status": "error", "message": "File exceeds 20 MB upload limit."}, status=413)
                    buf.extend(chunk)
                file_bytes = bytes(buf)
                buf.clear()

        if not file_bytes:
            return _resp({"status": "error", "message": "Missing media file."}, status=400)

        validation_err = _validate_media_payload(media_type, filename, file_bytes)
        if validation_err:
            file_bytes = None
            return _resp({"status": "error", "message": validation_err}, status=415)

        inp = BufferedInputFile(file_bytes, filename=filename)
        file_bytes = None
        sender_map = {
            "photo": (bot.send_photo, "photo"),
            "video": (bot.send_video, "video"),
            "animation": (bot.send_animation, "animation"),
            "audio": (bot.send_audio, "audio"),
            "document": (bot.send_document, "document"),
        }
        send_fn, arg_name = sender_map.get(media_type, (bot.send_document, "document"))
        sent = None
        try:
            sent = await send_fn(chat_id=stage_chat_id, **{arg_name: inp}, disable_notification=True)
            fid = _extract_sent_file_id(sent, media_type) or _extract_sent_file_id(sent, "document")
            if not fid:
                return _resp({"status": "error", "message": "Telegram did not return a file_id."}, status=500)
            return _resp({"status": "ok", "file_id": fid, "media_type": media_type, "filename": filename})
        except Exception as e:
            return _resp({"status": "error", "message": f"Staging upload failed (verify SCHEDULER_MEDIA_STAGE_CHAT_ID permissions): {e}"}, status=502)
        finally:
            inp = None
            if sent is not None and getattr(sent, "message_id", None):
                try:
                    await bot.delete_message(chat_id=stage_chat_id, message_id=sent.message_id)
                except Exception:
                    pass

    async def pause_route(request: web.Request) -> web.Response:
        return await pause_resume_handler(request, False)

    async def resume_route(request: web.Request) -> web.Response:
        return await pause_resume_handler(request, True)

    async def preview_route(request: web.Request) -> web.Response:
        return await preview_or_test_handler(request, False)

    async def test_route(request: web.Request) -> web.Response:
        return await preview_or_test_handler(request, True)

    # Route bindings + CORS preflight
    routes = [
        ("POST", "/api/auth/login", login_handler),
        ("POST", "/api/auth/logout", logout_handler),
        ("GET", "/api/auth/me", me_handler),
        ("GET", "/api/scheduler/stats", stats_handler),
        ("GET", "/api/scheduler/groups", groups_handler),
        ("GET", "/api/scheduler/schedules", list_schedules_handler),
        ("POST", "/api/scheduler/schedules", create_schedule_handler),
        ("GET", "/api/scheduler/schedules/{schedule_id}", get_schedule_handler),
        ("PUT", "/api/scheduler/schedules/{schedule_id}", update_schedule_handler),
        ("DELETE", "/api/scheduler/schedules/{schedule_id}", delete_schedule_handler),
        ("POST", "/api/scheduler/schedules/{schedule_id}/pause", pause_route),
        ("POST", "/api/scheduler/schedules/{schedule_id}/resume", resume_route),
        ("POST", "/api/scheduler/schedules/{schedule_id}/preview", preview_route),
        ("POST", "/api/scheduler/schedules/{schedule_id}/test", test_route),
        ("GET", "/api/scheduler/schedules/{schedule_id}/logs", logs_handler),
        ("GET", "/api/scheduler/logs", logs_handler),
        ("POST", "/api/scheduler/upload-media", upload_media_handler),
    ]
    seen_paths: set[str] = set()
    for method, path, fn in routes:
        app.router.add_route(method, path, fn)
        if path not in seen_paths:
            seen_paths.add(path)
            app.router.add_options(path, options_handler)

    return auth_mgr
