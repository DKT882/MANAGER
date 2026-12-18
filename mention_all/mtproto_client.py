"""
Persistent Bot-Only MTProto Client Manager using Telethon.
Authenticates strictly using BotFather BOT_TOKEN + API_ID + API_HASH.
Never prompts for personal phone numbers, OTPs, passwords, or user sessions.
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from typing import Any, AsyncIterator, Optional, Tuple

from telethon import TelegramClient, errors, functions, types
from telethon.sessions import MemorySession

logger = logging.getLogger("Manager.MTProto")


def redact_secrets(text: str, bot_token: Optional[str] = None, api_hash: Optional[str] = None) -> str:
    """Removes sensitive credentials from strings before logging or user reporting."""
    if not text:
        return ""
    sanitized = str(text)
    tok = (bot_token or os.getenv("BOT_TOKEN", "")).strip()
    ahash = (api_hash or os.getenv("API_HASH", "") or os.getenv("TELEGRAM_API_HASH", "")).strip()
    if tok:
        sanitized = sanitized.replace(tok, "[REDACTED_TOKEN]")
    if ahash:
        sanitized = sanitized.replace(ahash, "[REDACTED_HASH]")
    return sanitized


class MTProtoBotClient:
    """
    Manages a single persistent Telethon MTProto connection authenticated as the Bot account.
    Designed to run alongside aiogram on the shared asyncio event loop with receive_updates=False.
    """

    def __init__(
        self,
        bot_token: Optional[str] = None,
        api_id: Optional[int] = None,
        api_hash: Optional[str] = None,
        session_dir: Optional[str] = None,
    ) -> None:
        self._bot_token = (bot_token or os.getenv("BOT_TOKEN", "")).strip()
        raw_api_id = api_id if api_id is not None else (os.getenv("API_ID") or os.getenv("TELEGRAM_API_ID") or "").strip()
        try:
            self._api_id: int = int(raw_api_id) if raw_api_id else 0
        except (ValueError, TypeError):
            self._api_id = 0
        self._api_hash = (api_hash or os.getenv("API_HASH") or os.getenv("TELEGRAM_API_HASH") or "").strip()
        self._session_dir = session_dir or os.getenv("MTPROTO_SESSION_DIR", ".sessions")

        self._client: Optional[TelegramClient] = None
        self._connect_lock = asyncio.Lock()
        self._started = False
        self._bot_id: Optional[int] = None
        self._bot_username: Optional[str] = None
        self._last_error: str = ""

    @property
    def is_configured(self) -> bool:
        return bool(self._bot_token and self._api_id > 0 and self._api_hash)

    @property
    def is_ready(self) -> bool:
        return bool(
            self._started
            and self._client is not None
            and self._client.is_connected()
            and self._bot_id is not None
        )

    @property
    def last_error(self) -> str:
        return self._last_error

    @property
    def bot_id(self) -> Optional[int]:
        return self._bot_id

    @property
    def bot_username(self) -> Optional[str]:
        return self._bot_username

    def _build_session(self) -> Any:
        """Creates an independent bot-only session path (falls back to MemorySession if read-only FS)."""
        bot_prefix = self._bot_token.split(":", 1)[0] if ":" in self._bot_token else "bot"
        safe_prefix = "".join(ch for ch in bot_prefix if ch.isalnum()) or "bot"
        try:
            base = Path(self._session_dir)
            base.mkdir(parents=True, exist_ok=True)
            session_path = base / f"manager_mtproto_{safe_prefix}.session"
            return str(session_path)
        except Exception:
            return MemorySession()

    async def start(self) -> bool:
        """
        Connects and authenticates the independent MTProto bot session.
        Strictly verifies that the authenticated entity is a Bot account.
        """
        async with self._connect_lock:
            if self.is_ready:
                return True

            if not self.is_configured:
                self._last_error = "MTProto credentials (API_ID / API_HASH / BOT_TOKEN) are not configured."
                return False

            try:
                loop = asyncio.get_running_loop()
                if self._client is None:
                    session = self._build_session()
                    self._client = TelegramClient(
                        session,
                        self._api_id,
                        self._api_hash,
                        loop=loop,
                        receive_updates=False,
                        flood_sleep_threshold=0,
                        auto_reconnect=True,
                        entity_cache_limit=2000,
                        request_retries=3,
                        connection_retries=3,
                    )

                if not self._client.is_connected():
                    await self._client.connect()

                # Bot-only non-interactive authentication (never prompts for phone/OTP/password)
                if not await self._client.is_user_authorized():
                    await self._client.sign_in(bot_token=self._bot_token)

                me = await self._client.get_me()
                if not me or not getattr(me, "bot", False):
                    self._last_error = "Security violation: MTProto session does not belong to a Bot account."
                    logger.error(self._last_error)
                    await self._safe_disconnect()
                    return False

                # Ensure session matches the active BOT_TOKEN bot ID when token contains numeric prefix
                if ":" in self._bot_token:
                    expected_id_str = self._bot_token.split(":", 1)[0]
                    if expected_id_str.isdigit() and int(expected_id_str) != me.id:
                        logger.warning("[MTPROTO] Session bot ID mismatch; re-authenticating bot token.")
                        await self._client.log_out()
                        await self._client.sign_in(bot_token=self._bot_token)
                        me = await self._client.get_me()
                        if not me or not getattr(me, "bot", False):
                            self._last_error = "Failed to verify bot account after re-authentication."
                            await self._safe_disconnect()
                            return False

                self._bot_id = int(me.id)
                self._bot_username = getattr(me, "username", None)
                self._started = True
                self._last_error = ""
                logger.info(
                    f"[MTPROTO] Authenticated bot session @{self._bot_username or 'bot'} (ID: {self._bot_id})."
                )
                return True
            except Exception as e:
                self._started = False
                self._last_error = redact_secrets(str(e), self._bot_token, self._api_hash)
                logger.error(f"[MTPROTO] Failed to start MTProto bot session: {self._last_error}")
                return False

    async def ensure_connected(self) -> bool:
        """Ensures the persistent MTProto client is connected and authorized."""
        if self.is_ready:
            return True
        return await self.start()

    async def _safe_disconnect(self) -> None:
        self._started = False
        if self._client is not None:
            try:
                await self._client.disconnect()
            except Exception:
                pass

    async def stop(self) -> None:
        """Gracefully closes the persistent MTProto connection."""
        async with self._connect_lock:
            await self._safe_disconnect()
            logger.info("[MTPROTO] Disconnected bot session cleanly.")

    async def resolve_chat_entity(self, chat_id: int, aiogram_bot: Any = None) -> Any:
        """
        Resolves a Telegram group/supergroup InputPeer entity via MTProto.
        Handles fresh bot session cache misses safely without calling getDialogs().
        """
        if not await self.ensure_connected() or self._client is None:
            raise RuntimeError(self._last_error or "MTProto client is not connected.")

        try:
            return await self._client.get_input_entity(chat_id)
        except Exception:
            pass

        # Fallback 1: Resolve Supergroup/Channel directly by PeerChannel ID
        s_cid = str(chat_id)
        if s_cid.startswith("-100") and s_cid[4:].isdigit():
            chan_id = int(s_cid[4:])
            try:
                res = await self._client(
                    functions.channels.GetChannelsRequest(id=[types.InputChannel(chan_id, 0)])
                )
                if getattr(res, "chats", None):
                    return await self._client.get_input_entity(res.chats[0])
            except Exception:
                pass
        elif chat_id < 0:
            # Fallback 1B: Basic Group (PeerChat)
            try:
                return types.InputPeerChat(abs(chat_id))
            except Exception:
                pass

        # Fallback 2: Resolve public supergroup via Bot API username lookup
        if aiogram_bot is not None:
            try:
                chat_obj = await aiogram_bot.get_chat(chat_id)
                uname = getattr(chat_obj, "username", None)
                if uname:
                    return await self._client.get_input_entity(f"@{uname}")
            except Exception:
                pass

        return await self._client.get_input_entity(chat_id)

    async def iter_accessible_participants(
        self,
        chat_entity: Any,
    ) -> AsyncIterator[Tuple[Any, Optional[int]]]:
        """
        Lazily streams accessible participants from Telegram using Telethon's async pagination.
        Yields (telethon_user, reported_total_members_or_none).
        """
        if not await self.ensure_connected() or self._client is None:
            raise RuntimeError(self._last_error or "MTProto client is not connected.")

        it = self._client.iter_participants(chat_entity)
        async for user in it:
            yield user, getattr(it, "total", None)

    async def get_chat_total_members(self, chat_entity: Any) -> Optional[int]:
        """Fetches reported total participants count for partial-access detection."""
        if not await self.ensure_connected() or self._client is None:
            return None
        try:
            it = self._client.iter_participants(chat_entity, limit=0)
            async for _ in it:
                break
            return getattr(it, "total", None)
        except Exception:
            return None

    async def send_message(
        self,
        chat_entity: Any,
        message: str,
        formatting_entities: Optional[list] = None,
        reply_to: Optional[int] = None,
        link_preview: bool = True,
    ) -> Any:
        """Sends a formatted message with exact entities, reply target, and native link preview."""
        if not await self.ensure_connected() or self._client is None:
            raise RuntimeError(self._last_error or "MTProto client is not connected.")

        return await self._client.send_message(
            entity=chat_entity,
            message=message,
            formatting_entities=formatting_entities,
            reply_to=reply_to,
            link_preview=link_preview,
        )
