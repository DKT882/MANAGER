"""
Centralized Group-Specific Administrator Authorization & Role Enforcement Service.
Consolidates Group Owner, Verified Anonymous Admin, Authorized Admin (/addadmin),
Legacy Exempted Admin (/addexcept), Promote Powers, and Delegation enforcement.
"""

from __future__ import annotations

import time
from typing import Any, Dict, Optional, Set, Tuple

from aiogram import Bot
from aiogram.types import ChatMemberAdministrator, ChatMemberOwner

from database import DatabaseService


class AuthorizationService:
    """
    Centralized permission validator shared across group commands,
    private DM settings, inline callbacks, and moderation exemptions.
    """

    def __init__(
        self,
        settings_provider,
        authorized_admins_cache: Dict[int, Dict[int, Dict[str, Any]]],
        admin_cache: Dict[Tuple[int, int], Tuple[float, set, bool, bool]],
        admin_cache_ttl: float = 60.0,
    ) -> None:
        self._get_settings = settings_provider
        self._auth_admins_cache = authorized_admins_cache
        self._admin_cache = admin_cache
        self._admin_cache_ttl = admin_cache_ttl

    def invalidate_admin_cache(self, chat_id: int, user_id: Optional[int] = None) -> None:
        if user_id is not None:
            self._admin_cache.pop((int(chat_id), int(user_id)), None)
        else:
            for k in [k for k in self._admin_cache if k[0] == int(chat_id)]:
                self._admin_cache.pop(k, None)

    @staticmethod
    def is_unrelated_channel_sender(chat_id: int, sender_chat_id: Optional[int]) -> bool:
        """Detects messages sent on behalf of another channel/chat rather than the current group."""
        return sender_chat_id is not None and int(sender_chat_id) != int(chat_id)

    async def get_telegram_role(
        self,
        bot: Bot,
        chat_id: int,
        user_id: int,
        sender_chat_id: Optional[int] = None,
        is_dm: bool = False,
    ) -> Tuple[str, Set[str], bool]:
        """
        Resolves the user's actual Telegram role in chat_id.
        Returns: (role, permissions_set, is_anonymous)
        where role is one of: 'owner', 'anon_admin', 'tg_admin', 'member', 'none'.
        """
        if not chat_id:
            return "none", set(), False

        # Strictly reject unrelated channel senders in group messages
        if not is_dm and self.is_unrelated_channel_sender(chat_id, sender_chat_id):
            return "none", set(), False

        # Verified anonymous group admin speaking as the current group itself (Group context only)
        if not is_dm and sender_chat_id is not None and int(sender_chat_id) == int(chat_id):
            if user_id in (1087968824, 0, None):
                return "anon_admin", {"is_admin", "is_anonymous"}, True

        # Reject anonymous/service pseudo-IDs in DM or without verified group sender_chat_id
        if not user_id or int(user_id) in (1087968824, 777000):
            return "none", set(), False

        uid = int(user_id)
        cid = int(chat_id)
        now = time.monotonic()
        cache_key = (cid, uid)

        if cache_key in self._admin_cache:
            cached_time, perms, is_owner, is_anon = self._admin_cache[cache_key]
            if (now - cached_time) < self._admin_cache_ttl:
                if is_owner:
                    return "owner", set(perms) | {"is_admin", "owner"}, False
                if is_anon:
                    return "anon_admin", set(perms), True
                if perms and "is_admin" in perms:
                    return "tg_admin", set(perms), False
                return "member", set(), False

        # Bound ADMIN_CACHE cleanly
        if len(self._admin_cache) >= 300:
            for k in list(self._admin_cache.keys()):
                if (now - self._admin_cache[k][0]) > self._admin_cache_ttl:
                    self._admin_cache.pop(k, None)
            if len(self._admin_cache) >= 300:
                for k in list(self._admin_cache.keys())[:50]:
                    self._admin_cache.pop(k, None)

        try:
            member = await bot.get_chat_member(chat_id=cid, user_id=uid)
            if isinstance(member, ChatMemberOwner):
                perms = {"is_admin", "owner"}
                self._admin_cache[cache_key] = (now, perms, True, False)
                return "owner", perms, False
            if isinstance(member, ChatMemberAdministrator):
                is_anon = bool(getattr(member, "is_anonymous", False))
                perms: Set[str] = {"is_admin"}
                if is_anon:
                    perms.add("is_anonymous")
                if getattr(member, "can_restrict_members", False):
                    perms.add("can_restrict_members")
                if getattr(member, "can_delete_messages", False):
                    perms.add("can_delete_messages")
                if getattr(member, "can_pin_messages", False):
                    perms.add("can_pin_messages")
                if getattr(member, "can_promote_members", False):
                    perms.add("can_promote_members")
                if getattr(member, "can_change_info", False):
                    perms.add("can_change_info")
                if getattr(member, "can_invite_users", False):
                    perms.add("can_invite_users")
                self._admin_cache[cache_key] = (now, perms, False, is_anon)
                if is_anon:
                    return "anon_admin", perms, True
                return "tg_admin", perms, is_anon
            self._admin_cache[cache_key] = (now, set(), False, False)
            return "member", set(), False
        except Exception:
            return "none", set(), False

    async def get_authorized_admin_record(self, chat_id: int, user_id: int) -> Optional[Dict[str, Any]]:
        """Retrieves group-specific /addadmin record from RAM cache or MongoDB fallback."""
        cid, uid = int(chat_id), int(user_id)
        chat_map = self._auth_admins_cache.get(cid)
        if chat_map and uid in chat_map:
            return chat_map[uid]
        db_rec = await DatabaseService.get_authorized_admin(cid, uid)
        if db_rec is not None:
            self._auth_admins_cache.setdefault(cid, {})[uid] = db_rec
        return db_rec

    def revoke_authorized_admin_local_and_db(self, chat_id: int, user_id: int) -> None:
        cid, uid = int(chat_id), int(user_id)
        if cid in self._auth_admins_cache:
            self._auth_admins_cache[cid].pop(uid, None)
        DatabaseService.delete_authorized_admin_background(cid, uid)

    async def check_manager_authorization(
        self,
        bot: Bot,
        chat_id: int,
        user_id: int,
        sender_chat_id: Optional[int] = None,
        is_dm: bool = False,
    ) -> Tuple[bool, str, bool]:
        """
        Centralized verification for MANAGER protected settings, profile checks config,
        /free member exemptions, and DM group settings access.
        Returns: (is_authorized, effective_role, can_delegate)
        """
        if not chat_id:
            return False, "none", False

        role, _, is_anon = await self.get_telegram_role(
            bot, chat_id, user_id, sender_chat_id=sender_chat_id, is_dm=is_dm
        )

        # 1. Group Owner always authorized (cannot be removed)
        if role == "owner":
            return True, "owner", True

        # 2. Verified Anonymous Admin (GroupAnonymousBot in group, or personal user with is_anonymous=True)
        if role == "anon_admin":
            return True, "anon_admin", True

        if not user_id or int(user_id) in (1087968824, 777000):
            return False, "none", False

        uid = int(user_id)
        cid = int(chat_id)

        # 3. Group-specific Authorized Admin (/addadmin) - must STILL hold Telegram admin status
        auth_rec = await self.get_authorized_admin_record(cid, uid)
        if auth_rec is not None:
            if role == "tg_admin":
                return True, "authorized_admin", bool(auth_rec.get("can_delegate", False))
            # Automatically invalidate authorization if user lost Telegram admin status
            self.revoke_authorized_admin_local_and_db(cid, uid)
            return False, "demoted", False

        # 4. Backward-compatible Legacy Excepted Admins (/addexcept)
        settings = self._get_settings(cid)
        raw_excepted = settings.get("excepted_admins", [])
        excepted_ints = {int(x) for x in raw_excepted if str(x).lstrip("-").isdigit()}
        if uid in excepted_ints:
            return True, "excepted_admin", False

        return False, role, False

    async def can_manage_authorized_admins(
        self,
        bot: Bot,
        chat_id: int,
        user_id: int,
        sender_chat_id: Optional[int] = None,
        is_dm: bool = False,
    ) -> bool:
        """
        Checks whether actor can add or remove authorized MANAGER admins.
        Permits Group Owner, Anonymous Admin (in group or via DM with is_anonymous=True),
        or an Authorized Admin with explicit delegation rights when admin_delegation_enabled is True.
        """
        allowed, role, can_delegate = await self.check_manager_authorization(
            bot, chat_id, user_id, sender_chat_id=sender_chat_id, is_dm=is_dm
        )
        if not allowed:
            return False
        if role in ("owner", "anon_admin"):
            return True
        if role == "authorized_admin":
            settings = self._get_settings(chat_id)
            return bool(settings.get("admin_delegation_enabled", False) and can_delegate)
        return False

    async def can_manage_delegation_policy(
        self,
        bot: Bot,
        chat_id: int,
        user_id: int,
        sender_chat_id: Optional[int] = None,
        is_dm: bool = False,
    ) -> bool:
        """
        Strictly restricts modifying delegation policy or per-admin delegation flags
        to the Group Owner or Anonymous Admin (in group or via DM with is_anonymous=True).
        Prevents privilege escalation.
        """
        role, _, _ = await self.get_telegram_role(
            bot, chat_id, user_id, sender_chat_id=sender_chat_id, is_dm=is_dm
        )
        if role == "owner":
            return True
        if role == "anon_admin":
            return True
        return False
