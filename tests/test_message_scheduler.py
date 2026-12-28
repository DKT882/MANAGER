import asyncio
from datetime import datetime, timedelta, timezone
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from aiohttp import FormData, web
from aiohttp.test_utils import AioHTTPTestCase
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import ChatMemberAdministrator, ChatMemberMember, ChatMemberOwner, User

import bot
from message_scheduler import (
    MessageSchedulerEngine,
    build_aiogram_keyboard,
    match_keywords,
    normalize_keywords,
    parse_duration_seconds,
    parse_random_duration_range,
)
from message_scheduler.models import MessageScheduleModel, validate_button_url, validate_remote_media_url
from message_scheduler.api import register_scheduler_routes
from message_scheduler.tg_ui import SCHED_DRAFTS, handle_scheduler_callback, handle_scheduler_dm_input


class TestSchedulerModelsAndHelpers(unittest.TestCase):
    def test_duration_and_random_range_validation(self):
        self.assertEqual(parse_duration_seconds("10s"), 10)
        self.assertEqual(parse_duration_seconds("30s"), 30)
        self.assertEqual(parse_duration_seconds("1m"), 60)
        self.assertEqual(parse_duration_seconds("2m"), 120)
        self.assertEqual(parse_duration_seconds("15m"), 900)
        self.assertEqual(parse_duration_seconds("1m 30s"), 90)
        self.assertIsNone(parse_duration_seconds("0s"))
        self.assertIsNone(parse_duration_seconds("-5m"))
        self.assertIsNone(parse_duration_seconds("2s"))  # below 5s safe min
        self.assertIsNone(parse_duration_seconds("abc"))

        self.assertEqual(parse_random_duration_range("10s,2m"), (10, 120))
        self.assertEqual(parse_random_duration_range("30s - 5m"), (30, 300))
        self.assertIsNone(parse_random_duration_range("5m,1m"))  # min > max
        self.assertIsNone(parse_random_duration_range("0s,1m"))

    def test_keyword_normalization_unicode_and_matching(self):
        kws = normalize_keywords(" hello ,  HELP , hello , , good   morning , ｈｅｌｌｏ ")
        # Unicode NFKC normalizes 'ｈｅｌｌｏ' -> 'hello' (deduplicated)
        self.assertEqual(kws, ["hello", "HELP", "good morning"])

        self.assertTrue(match_keywords("Good   Morning everyone!", kws, "contains"))
        self.assertTrue(match_keywords("Say HELLO world", kws, "whole_word"))
        self.assertFalse(match_keywords("hellothere", kws, "whole_word"))
        self.assertTrue(match_keywords("  hello  ", kws, "exact"))
        self.assertFalse(match_keywords("hello world", kws, "exact"))

    def test_styled_inline_keyboard_builder(self):
        kb = build_aiogram_keyboard([
            [
                {"text": "Blue", "url": "https://example.com", "style": "primary"},
                {"text": "Green", "url": "tg://resolve?domain=durov", "style": "success"},
            ],
            [
                {"text": "Red", "url": "@example", "style": "danger"},
                {"text": "Def", "url": "https://t.me/test", "style": "default"},
            ],
        ])
        self.assertIsNotNone(kb)
        self.assertEqual(len(kb.inline_keyboard), 2)
        self.assertEqual(kb.inline_keyboard[0][0].style, "primary")
        self.assertEqual(kb.inline_keyboard[0][1].style, "success")
        self.assertEqual(kb.inline_keyboard[1][0].style, "danger")
        self.assertEqual(kb.inline_keyboard[1][0].url, "https://t.me/example")
        self.assertIsNone(kb.inline_keyboard[1][1].style)


class TestSchedulerEngineAndTelegramUI(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.chat_a = -100111111111
        self.chat_b = -100222222222
        self.chat_c = -100333333333
        self.mock_bot = MagicMock()
        self.mock_bot.id = 999000
        self._mid_seq = 1000

        async def _next_msg(**kwargs):
            self._mid_seq += 1
            return SimpleNamespace(
                message_id=self._mid_seq,
                photo=[SimpleNamespace(file_id=f"fid_{self._mid_seq}")],
            )

        self.mock_bot.send_message = AsyncMock(side_effect=_next_msg)
        self.mock_bot.send_photo = AsyncMock(side_effect=_next_msg)
        self.mock_bot.send_media_group = AsyncMock(
            side_effect=lambda **kwargs: [
                SimpleNamespace(message_id=2001, photo=[SimpleNamespace(file_id="alb1")]),
                SimpleNamespace(message_id=2002, photo=[SimpleNamespace(file_id="alb2")]),
            ]
        )
        self.mock_bot.delete_message = AsyncMock()
        self.engine = MessageSchedulerEngine(
            bot_provider=lambda: self.mock_bot,
            eligible_groups_provider=lambda: [self.chat_a, self.chat_b, self.chat_c],
        )
        SCHED_DRAFTS.clear()
        bot.PENDING_CUSTOM_INPUT.clear()
        bot.CHAT_TITLES[self.chat_a] = "Alpha Group"
        bot.CHAT_TITLES[self.chat_b] = "Beta Group"

    async def test_fixed_random_combined_triggers_autoreply_delprev_and_albums(self):
        with patch("database.service.DatabaseService.upsert_message_schedule", new=AsyncMock(return_value=True)), \
             patch("database.service.DatabaseService.upsert_schedule_state_background", new=MagicMock()), \
             patch("database.service.DatabaseService.insert_schedule_log_background", new=MagicMock()), \
             patch("database.service.DatabaseService.claim_schedule_state_lock", new=AsyncMock(return_value=True)):

            # 1. Combined Duration + Keywords + AutoReply + DeletePrevious schedule in Chat A
            s1 = await self.engine.create_schedule({
                "name": "Combined Promo",
                "scope": "GROUP",
                "chat_id": self.chat_a,
                "delete_previous": True,
                "auto_reply": True,
                "duration_enabled": True,
                "duration_mode": "FIXED",
                "fixed_seconds": 60,
                "keywords_enabled": True,
                "keywords": ["hello", "help"],
                "keyword_cooldown_sec": 0,
                "message": {
                    "msg_type": "text",
                    "text": "<b>Hello!</b>",
                    "buttons": [[{"text": "Docs", "url": "https://example.com", "style": "primary"}]],
                },
            })

            # Second independent schedule in the SAME group (multi-schedule support)
            s2 = await self.engine.create_schedule({
                "name": "Album Schedule",
                "scope": "GROUP",
                "chat_id": self.chat_a,
                "delete_previous": True,
                "duration_enabled": True,
                "duration_mode": "RANDOM",
                "min_seconds": 10,
                "max_seconds": 25,
                "message": {
                    "msg_type": "media_group",
                    "caption": "Album caption",
                    "media_items": [
                        {"type": "photo", "url": "https://example.com/1.jpg"},
                        {"type": "photo", "file_id": "existing_fid_2"},
                    ],
                    "buttons": [[{"text": "Open", "url": "https://example.com", "style": "success"}]],
                },
            })

            # Incoming user message matches MULTIPLE keywords ('hello' & 'help') -> triggers ONCE, replies to message
            orig_next = self.engine.get_primary_group_state(s1["schedule_id"], self.chat_a)["next_execution_at"]
            msg = SimpleNamespace(
                chat=SimpleNamespace(id=self.chat_a, type=ChatType.SUPERGROUP),
                from_user=User(id=42, is_bot=False, first_name="Member"),
                message_id=55,
                message_thread_id=7,
                text="hello please help me",
                caption=None,
            )
            await self.engine.on_incoming_group_message(msg, self.mock_bot)
            await asyncio.sleep(0.05)

            self.assertEqual(self.mock_bot.send_message.await_count, 1)
            kw_call = self.mock_bot.send_message.await_args.kwargs
            self.assertEqual(kw_call["reply_to_message_id"], 55)
            self.assertEqual(kw_call["message_thread_id"], 7)
            # Keyword trigger must NOT reset/postpone independent duration timer!
            after_kw_next = self.engine.get_primary_group_state(s1["schedule_id"], self.chat_a)["next_execution_at"]
            self.assertEqual(orig_next, after_kw_next)

            # Bot's own message MUST be ignored (no recursive loop)
            bot_msg = SimpleNamespace(
                chat=SimpleNamespace(id=self.chat_a, type=ChatType.SUPERGROUP),
                from_user=User(id=999000, is_bot=True, first_name="Manager"),
                message_id=56,
                message_thread_id=None,
                text="hello help",
                caption=None,
            )
            await self.engine.on_incoming_group_message(bot_msg, self.mock_bot)
            await asyncio.sleep(0.05)
            self.assertEqual(self.mock_bot.send_message.await_count, 1)

            # Duration trigger on s1: deletes previous message (1001), sends reply to latest user msg (55)
            res_dur = await self.engine.execute_delivery(s1["schedule_id"], self.chat_a, trigger_type="DURATION", reply_to_message_id=55)
            self.assertTrue(res_dur["ok"])
            self.mock_bot.delete_message.assert_awaited_with(chat_id=self.chat_a, message_id=1001)

            # Media album s2: sends album (2001, 2002) + separate button msg (1003), caches file_id from URL,
            # and on next run deletes ALL 3 previous message IDs without touching s1's message!
            res_alb1 = await self.engine.execute_delivery(s2["schedule_id"], self.chat_a, trigger_type="DURATION")
            self.assertTrue(res_alb1["ok"])
            self.assertEqual(len(res_alb1["message_ids"]), 3)
            self.assertEqual(self.engine.get_schedule(s2["schedule_id"])["message"]["media_items"][0]["file_id"], "alb1")

            self.mock_bot.delete_message.reset_mock()
            await self.engine.execute_delivery(s2["schedule_id"], self.chat_a, trigger_type="DURATION")
            deleted_mids = {c.kwargs["message_id"] for c in self.mock_bot.delete_message.await_args_list}
            self.assertEqual(deleted_mids, set(res_alb1["message_ids"]))

            # Inactive schedule (Duration OFF + Keywords OFF) does not trigger
            s_off = await self.engine.create_schedule({
                "name": "Inactive",
                "scope": "GROUP",
                "chat_id": self.chat_a,
                "duration_enabled": False,
                "keywords_enabled": False,
                "message": {"msg_type": "text", "text": "Never"},
            })
            due, _ = self.engine._collect_due_jobs(datetime.now(timezone.utc) + timedelta(days=1))
            self.assertFalse(any(sid == s_off["schedule_id"] for sid, _ in due))

    async def test_global_schedule_isolation_new_groups_retries_and_recovery(self):
        with patch("database.service.DatabaseService.upsert_message_schedule", new=AsyncMock(return_value=True)), \
             patch("database.service.DatabaseService.upsert_schedule_state_background", new=MagicMock()), \
             patch("database.service.DatabaseService.insert_schedule_log_background", new=MagicMock()), \
             patch("database.service.DatabaseService.claim_schedule_state_lock", new=AsyncMock(return_value=True)):

            g = await self.engine.create_schedule({
                "name": "Global Notice",
                "scope": "GLOBAL",
                "apply_mode": "all",
                "excluded_chat_ids": [self.chat_c],
                "apply_to_new_groups": True,
                "delete_previous": True,
                "duration_enabled": True,
                "duration_mode": "RANDOM",
                "min_seconds": 15,
                "max_seconds": 45,
                "message": {"msg_type": "photo", "media_url": "https://example.com/pic.png", "caption": "Global"},
            })

            targets = self.engine.resolve_target_groups(g)
            self.assertEqual(set(targets), {self.chat_a, self.chat_b})  # chat_c excluded

            # Execute independently in chat_a and chat_b -> separate prev_message_ids
            r_a = await self.engine.execute_delivery(g["schedule_id"], self.chat_a)
            r_b = await self.engine.execute_delivery(g["schedule_id"], self.chat_b)
            self.assertNotEqual(r_a["message_ids"], r_b["message_ids"])
            self.assertEqual(
                self.engine.get_primary_group_state(g["schedule_id"], self.chat_a)["prev_message_ids"],
                r_a["message_ids"],
            )
            self.assertEqual(
                self.engine.get_primary_group_state(g["schedule_id"], self.chat_b)["prev_message_ids"],
                r_b["message_ids"],
            )

            # New group connected -> auto-initialized
            chat_new = -100444444444
            self.engine.on_new_group_connected(chat_new)
            self.assertIsNotNone(self.engine.get_primary_group_state(g["schedule_id"], chat_new))

            # FloodWait retry succeeds without crashing
            call_cnt = [0]

            async def _flaky_photo(**kwargs):
                call_cnt[0] += 1
                if call_cnt[0] == 1:
                    raise TelegramRetryAfter(method=MagicMock(), message="Flood", retry_after=0)
                return SimpleNamespace(message_id=7777, photo=[SimpleNamespace(file_id="fid_photo_ok")])

            self.mock_bot.send_photo = AsyncMock(side_effect=_flaky_photo)
            with patch("asyncio.sleep", new=AsyncMock()):
                r_retry = await self.engine.execute_delivery(g["schedule_id"], self.chat_a)
            self.assertTrue(r_retry["ok"])
            self.assertEqual(call_cnt[0], 2)

            # Restart recovery: past due next_execution_at moves into future & abandoned locks cleared
            past_dt = datetime.now(timezone.utc) - timedelta(hours=2)
            with patch("database.service.DatabaseService.load_all_message_schedules", new=AsyncMock(return_value=[g])), \
                 patch("database.service.DatabaseService.load_all_schedule_states", new=AsyncMock(return_value=[{
                     "schedule_id": g["schedule_id"],
                     "chat_id": self.chat_a,
                     "status": "running",
                     "lock_owner": "dead-worker",
                     "next_execution_at": past_dt,
                 }])):
                loaded = await self.engine.hydrate_and_recover()
                self.assertEqual(loaded, 1)
                st_rec = self.engine.get_primary_group_state(g["schedule_id"], self.chat_a)
                self.assertEqual(st_rec["status"], "idle")
                self.assertIsNone(st_rec["lock_owner"])
                self.assertGreater(st_rec["next_execution_at"], datetime.now(timezone.utc) - timedelta(seconds=1))

    async def test_telegram_ui_permissions_and_global_isolation(self):
        owner = User(id=10, is_bot=False, first_name="Owner")
        member = User(id=20, is_bot=False, first_name="Member")
        auth_admin = User(id=30, is_bot=False, first_name="AuthAdmin")
        anon_personal = User(id=40, is_bot=False, first_name="AnonPersonal")
        plain_admin = User(id=50, is_bot=False, first_name="PlainAdmin")
        anon = User(id=1087968824, is_bot=True, first_name="GroupAnonymousBot")

        async def _gcm(chat_id, user_id):
            if user_id == 10:
                return ChatMemberOwner(user=owner, is_anonymous=False)
            if user_id in (30, 50):
                return MagicMock(spec=ChatMemberAdministrator, user=(auth_admin if user_id == 30 else plain_admin), is_anonymous=False)
            if user_id == 40:
                return MagicMock(spec=ChatMemberAdministrator, user=anon_personal, is_anonymous=True)
            return ChatMemberMember(user=member)

        self.mock_bot.get_chat_member = AsyncMock(side_effect=_gcm)
        bot.ADMIN_CACHE.clear()
        bot.AUTHORIZED_ADMINS_CACHE.clear()
        bot.AUTHORIZED_ADMINS_CACHE[self.chat_a][30] = {"chat_id": self.chat_a, "user_id": 30, "can_delegate": False}
        bot.CHAT_SETTINGS[self.chat_a] = bot.DEFAULT_CHAT_CONFIG.copy()

        with patch("database.service.DatabaseService.upsert_message_schedule", new=AsyncMock(return_value=True)), \
             patch("database.service.DatabaseService.delete_message_schedule", new=AsyncMock(return_value=True)), \
             patch("database.service.DatabaseService.upsert_schedule_state_background", new=MagicMock()):

            # Create 1 GLOBAL schedule and 1 GROUP B schedule -> must NEVER leak into GROUP A Telegram menu!
            g = await self.engine.create_schedule({
                "name": "Secret Global",
                "scope": "GLOBAL",
                "message": {"msg_type": "text", "text": "Global secret"},
            })
            other_local = await self.engine.create_schedule({
                "name": "Group B Schedule",
                "scope": "GROUP",
                "chat_id": self.chat_b,
                "message": {"msg_type": "text", "text": "B only"},
            })

            def _mk_q(user, data, is_dm=True, sender_chat_id=None):
                q = MagicMock()
                q.data = data
                q.from_user = user
                q.answer = AsyncMock()
                q.message = MagicMock()
                q.message.chat = SimpleNamespace(id=user.id if is_dm else self.chat_a, type=ChatType.PRIVATE if is_dm else ChatType.SUPERGROUP)
                q.message.sender_chat = SimpleNamespace(id=sender_chat_id) if sender_chat_id else None
                q.message.edit_text = AsyncMock()
                return q

            # Verified Anonymous Admin (in-group + personal is_anonymous=True in DM), Owner, & Authorized Admin are ALLOWED
            q_anon = _mk_q(anon, f"ms:menu:{self.chat_a}", is_dm=False, sender_chat_id=self.chat_a)
            await handle_scheduler_callback(
                q_anon, self.mock_bot, self.engine, bot.check_can_manage_local_scheduler,
                bot.get_cached_chat_title, bot.PENDING_CUSTOM_INPUT
            )
            q_anon.message.edit_text.assert_awaited_once()

            q_anon_dm = _mk_q(anon_personal, f"ms:menu:{self.chat_a}", is_dm=True)
            await handle_scheduler_callback(
                q_anon_dm, self.mock_bot, self.engine, bot.check_can_manage_local_scheduler,
                bot.get_cached_chat_title, bot.PENDING_CUSTOM_INPUT
            )
            q_anon_dm.message.edit_text.assert_awaited_once()

            q_auth_adm = _mk_q(auth_admin, f"ms:menu:{self.chat_a}", is_dm=True)
            await handle_scheduler_callback(
                q_auth_adm, self.mock_bot, self.engine, bot.check_can_manage_local_scheduler,
                bot.get_cached_chat_title, bot.PENDING_CUSTOM_INPUT
            )
            q_auth_adm.message.edit_text.assert_awaited_once()

            # Unrelated channel sender, ordinary unauthorized admin, and regular member are DENIED
            q_unrel = _mk_q(anon, f"ms:menu:{self.chat_a}", is_dm=False, sender_chat_id=-100999999999)
            await handle_scheduler_callback(
                q_unrel, self.mock_bot, self.engine, bot.check_can_manage_local_scheduler,
                bot.get_cached_chat_title, bot.PENDING_CUSTOM_INPUT
            )
            self.assertTrue(q_unrel.answer.await_args.kwargs.get("show_alert"))

            q_plain_adm = _mk_q(plain_admin, f"ms:menu:{self.chat_a}", is_dm=True)
            await handle_scheduler_callback(
                q_plain_adm, self.mock_bot, self.engine, bot.check_can_manage_local_scheduler,
                bot.get_cached_chat_title, bot.PENDING_CUSTOM_INPUT
            )
            self.assertTrue(q_plain_adm.answer.await_args.kwargs.get("show_alert"))

            q_mem = _mk_q(member, f"ms:menu:{self.chat_a}", is_dm=True)
            await handle_scheduler_callback(
                q_mem, self.mock_bot, self.engine, bot.check_can_manage_local_scheduler,
                bot.get_cached_chat_title, bot.PENDING_CUSTOM_INPUT
            )
            self.assertTrue(q_mem.answer.await_args.kwargs.get("show_alert"))

            # Owner trying manipulated callback with GLOBAL ID or Group B ID -> DENIED!
            q_tamper_g = _mk_q(owner, f"ms:view:{self.chat_a}:{g['schedule_id']}", is_dm=True)
            await handle_scheduler_callback(
                q_tamper_g, self.mock_bot, self.engine, bot.check_can_manage_local_scheduler,
                bot.get_cached_chat_title, bot.PENDING_CUSTOM_INPUT
            )
            self.assertIn("Access denied", q_tamper_g.answer.await_args.args[0])

            q_tamper_b = _mk_q(owner, f"ms:delok:{self.chat_a}:{other_local['schedule_id']}", is_dm=True)
            await handle_scheduler_callback(
                q_tamper_b, self.mock_bot, self.engine, bot.check_can_manage_local_scheduler,
                bot.get_cached_chat_title, bot.PENDING_CUSTOM_INPUT
            )
            self.assertIsNotNone(self.engine.get_schedule(other_local["schedule_id"]))

            # Owner toggles Link Bubble (preview) ON/OFF and creates, configures via DM input, and saves a local schedule
            await handle_scheduler_callback(
                _mk_q(owner, f"ms:new:{self.chat_a}"), self.mock_bot, self.engine,
                bot.check_can_manage_local_scheduler, bot.get_cached_chat_title, bot.PENDING_CUSTOM_INPUT
            )
            self.assertFalse(SCHED_DRAFTS[(owner.id, self.chat_a)]["message"]["disable_web_page_preview"])
            await handle_scheduler_callback(
                _mk_q(owner, f"ms:dtog:{self.chat_a}:linkprev"), self.mock_bot, self.engine,
                bot.check_can_manage_local_scheduler, bot.get_cached_chat_title, bot.PENDING_CUSTOM_INPUT
            )
            self.assertTrue(SCHED_DRAFTS[(owner.id, self.chat_a)]["message"]["disable_web_page_preview"])
            dm_msg = MagicMock(
                chat=SimpleNamespace(id=10, type=ChatType.PRIVATE),
                from_user=owner, text="Local Promo Text", caption=None, html_text="<b>Local Promo Text</b>",
                photo=None, video=None, animation=None, audio=None, document=None, media_group_id=None,
            )
            await handle_scheduler_dm_input(
                dm_msg, self.mock_bot, self.chat_a, "sched_msg", self.engine,
                bot.check_can_manage_local_scheduler, bot.get_cached_chat_title,
                bot.PENDING_CUSTOM_INPUT, AsyncMock(),
            )
            await handle_scheduler_callback(
                _mk_q(owner, f"ms:save:{self.chat_a}"), self.mock_bot, self.engine,
                bot.check_can_manage_local_scheduler, bot.get_cached_chat_title, bot.PENDING_CUSTOM_INPUT
            )
            local_a = self.engine.list_local_schedules(self.chat_a)
            self.assertEqual(len(local_a), 1)
            self.assertEqual(local_a[0]["scope"], "GROUP")

            # Listing in Telegram never includes Global schedule
            q_list = _mk_q(owner, f"ms:list:{self.chat_a}:0")
            await handle_scheduler_callback(
                q_list, self.mock_bot, self.engine, bot.check_can_manage_local_scheduler,
                bot.get_cached_chat_title, bot.PENDING_CUSTOM_INPUT
            )
            kb_btns = [b.text for r in q_list.message.edit_text.await_args.kwargs["reply_markup"].inline_keyboard for b in r]
            self.assertFalse(any("Secret Global" in t for t in kb_btns))


class TestSchedulerRestApiSecurityAndSync(AioHTTPTestCase):
    async def get_application(self):
        self.chat_a = -100555111222
        self.chat_b = -100555111333
        self.fake_bot = MagicMock()
        self.fake_bot.id = 999000
        self.fake_bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=501))

        owner = User(id=10, is_bot=False, first_name="OwnerA")
        admin_a = User(id=20, is_bot=False, first_name="AdminA")

        async def _gcm(chat_id, user_id):
            if chat_id == self.chat_a and user_id == 10:
                return ChatMemberOwner(user=owner, is_anonymous=False)
            if chat_id == self.chat_a and user_id == 20:
                return MagicMock(spec=ChatMemberAdministrator, user=admin_a, is_anonymous=False)
            return ChatMemberMember(user=User(id=user_id, is_bot=False, first_name="Mem"))

        self.fake_bot.get_chat_member = AsyncMock(side_effect=_gcm)

        self.engine = MessageSchedulerEngine(
            bot_provider=lambda: self.fake_bot,
            eligible_groups_provider=lambda: [self.chat_a, self.chat_b],
        )

        async def _groups_snap(b):
            return [
                {"chat_id": self.chat_a, "chat_title": "Group A", "bot_status": "Admin"},
                {"chat_id": self.chat_b, "chat_title": "Group B", "bot_status": "Admin"},
            ]

        async def _local_auth(b, cid, uid):
            return cid == self.chat_a and uid in (10, 20)

        app = web.Application()
        os.environ["DASHBOARD_ADMIN_SECRET"] = "test-super-secret-123"
        self.auth_mgr = register_scheduler_routes(
            app=app,
            engine=self.engine,
            bot_provider=lambda: self.fake_bot,
            groups_snapshot_provider=_groups_snap,
            local_admin_checker=_local_auth,
            cors_headers={"Access-Control-Allow-Origin": "*"},
        )
        return app

    async def test_api_rbac_crud_global_isolation_and_sync(self):
        with patch("database.service.DatabaseService.upsert_message_schedule", new=AsyncMock(return_value=True)), \
             patch("database.service.DatabaseService.delete_message_schedule", new=AsyncMock(return_value=True)), \
             patch("database.service.DatabaseService.upsert_schedule_state_background", new=MagicMock()), \
             patch("database.service.DatabaseService.insert_schedule_log_background", new=MagicMock()), \
             patch("database.service.DatabaseService.claim_schedule_state_lock", new=AsyncMock(return_value=True)):

            # 1. Unauthenticated access rejected
            r0 = await self.client.get("/api/scheduler/schedules?scope=GLOBAL")
            self.assertEqual(r0.status, 401)

            # 2. Owner login
            r_bad = await self.client.post("/api/auth/login", json={"password": "wrong"})
            self.assertEqual(r_bad.status, 401)

            r_login = await self.client.post("/api/auth/login", json={"password": "test-super-secret-123"})
            self.assertEqual(r_login.status, 200)
            owner_tok = (await r_login.json())["token"]
            owner_hdr = {"Authorization": f"Bearer {owner_tok}"}

            # 3. Owner creates a GLOBAL schedule and a LOCAL Group A schedule
            rg = await self.client.post("/api/scheduler/schedules", headers=owner_hdr, json={
                "name": "API Global",
                "scope": "GLOBAL",
                "duration_enabled": True,
                "duration_mode": "FIXED",
                "fixed_seconds": 30,
                "message": {"msg_type": "text", "text": "Global announcement"},
            })
            self.assertEqual(rg.status, 201)
            global_sid = (await rg.json())["schedule"]["schedule_id"]

            rl = await self.client.post("/api/scheduler/schedules", headers=owner_hdr, json={
                "name": "API Local A",
                "scope": "GROUP",
                "chat_id": self.chat_a,
                "keywords_enabled": True,
                "keywords": ["faq"],
                "message": {"msg_type": "text", "text": "Local FAQ"},
            })
            self.assertEqual(rl.status, 201)
            local_sid = (await rl.json())["schedule"]["schedule_id"]

            # 4. Group Admin token: strictly BLOCKED from GLOBAL schedules & foreign groups, ALLOWED on own local group
            adm_tok = self.auth_mgr.issue_token("group_admin", uid=20)
            adm_hdr = {"Authorization": f"Bearer {adm_tok}"}

            self.assertEqual((await self.client.get("/api/scheduler/schedules?scope=GLOBAL", headers=adm_hdr)).status, 403)
            self.assertEqual((await self.client.get(f"/api/scheduler/schedules/{global_sid}", headers=adm_hdr)).status, 403)
            self.assertEqual((await self.client.delete(f"/api/scheduler/schedules/{global_sid}", headers=adm_hdr)).status, 403)
            self.assertEqual((await self.client.post("/api/scheduler/schedules", headers=adm_hdr, json={
                "name": "Hack Global", "scope": "GLOBAL", "message": {"msg_type": "text", "text": "x"}
            })).status, 403)
            self.assertEqual((await self.client.get(f"/api/scheduler/schedules?scope=GROUP&chat_id={self.chat_b}", headers=adm_hdr)).status, 403)

            # Allowed on own Group A local schedule + Pause/Resume + Test send
            r_adm_ok = await self.client.get(f"/api/scheduler/schedules?scope=GROUP&chat_id={self.chat_a}", headers=adm_hdr)
            self.assertEqual(r_adm_ok.status, 200)
            self.assertEqual(len((await r_adm_ok.json())["schedules"]), 1)

            self.assertEqual((await self.client.post(f"/api/scheduler/schedules/{local_sid}/pause", headers=adm_hdr)).status, 200)
            self.assertFalse(self.engine.get_schedule(local_sid)["active"])
            self.assertEqual((await self.client.post(f"/api/scheduler/schedules/{local_sid}/resume", headers=adm_hdr)).status, 200)
            self.assertTrue(self.engine.get_schedule(local_sid)["active"])
            self.assertEqual((await self.client.post(f"/api/scheduler/schedules/{local_sid}/test", headers=adm_hdr, json={})).status, 200)

            # Stats check
            r_st = await self.client.get("/api/scheduler/stats", headers=owner_hdr)
            self.assertEqual(r_st.status, 200)
            stats = (await r_st.json())["stats"]
            self.assertEqual(stats["global_schedules"], 1)
            self.assertEqual(stats["local_schedules"], 1)
            self.assertGreaterEqual(stats["messages_sent"], 1)

    async def test_audit_media_staging_logout_bruteforce_and_preview_isolation(self):
        with patch("database.service.DatabaseService.upsert_message_schedule", new=AsyncMock(return_value=True)), \
             patch("database.service.DatabaseService.delete_message_schedule", new=AsyncMock(return_value=True)), \
             patch("database.service.DatabaseService.upsert_schedule_state_background", new=MagicMock()), \
             patch("database.service.DatabaseService.insert_schedule_log_background", new=MagicMock()), \
             patch("database.service.DatabaseService.claim_schedule_state_lock", new=AsyncMock(return_value=True)):

            r_login = await self.client.post("/api/auth/login", json={"password": "test-super-secret-123"})
            self.assertEqual(r_login.status, 200)
            owner_tok = (await r_login.json())["token"]
            owner_hdr = {"Authorization": f"Bearer {owner_tok}"}

            # Group admin cannot preview local schedule into foreign chat_b
            rl = await self.client.post("/api/scheduler/schedules", headers=owner_hdr, json={
                "name": "Priv Local",
                "scope": "GROUP",
                "chat_id": self.chat_a,
                "message": {"msg_type": "text", "text": "Hello"},
            })
            local_sid = (await rl.json())["schedule"]["schedule_id"]
            adm_tok = self.auth_mgr.issue_token("group_admin", uid=20)
            adm_hdr = {"Authorization": f"Bearer {adm_tok}"}
            r_forb_prev = await self.client.post(
                f"/api/scheduler/schedules/{local_sid}/preview",
                headers=adm_hdr,
                json={"target_chat_id": self.chat_b},
            )
            self.assertEqual(r_forb_prev.status, 403)

            # Media upload MUST fail (503) when SCHEDULER_MEDIA_STAGE_CHAT_ID is unset (no group fallback!)
            os.environ.pop("SCHEDULER_MEDIA_STAGE_CHAT_ID", None)
            self.fake_bot.send_photo = AsyncMock(return_value=SimpleNamespace(message_id=901, photo=[SimpleNamespace(file_id="fid_png_1")]))
            self.fake_bot.delete_message = AsyncMock(return_value=True)
            fd_no_env = FormData()
            fd_no_env.add_field("media_type", "photo")
            fd_no_env.add_field("chat_id", str(self.chat_a))
            fd_no_env.add_field("file", b"\x89PNG\r\n\x1a\nfake_png_body", filename="test.png")
            r_no_stage = await self.client.post("/api/scheduler/upload-media", headers=owner_hdr, data=fd_no_env)
            self.assertEqual(r_no_stage.status, 503)
            self.fake_bot.send_photo.assert_not_called()

            # With SCHEDULER_MEDIA_STAGE_CHAT_ID configured, executable/HTML masquerade is rejected (415)
            os.environ["SCHEDULER_MEDIA_STAGE_CHAT_ID"] = "-100999888777"
            fd_bad = FormData()
            fd_bad.add_field("media_type", "photo")
            fd_bad.add_field("file", b"<script>alert(1)</script>", filename="evil.png")
            r_bad_mime = await self.client.post("/api/scheduler/upload-media", headers=owner_hdr, data=fd_bad)
            self.assertEqual(r_bad_mime.status, 415)
            self.fake_bot.send_photo.assert_not_called()

            # Valid PNG uploads STRICTLY to configured private staging chat & deletes staging message
            fd_ok = FormData()
            fd_ok.add_field("media_type", "photo")
            fd_ok.add_field("chat_id", str(self.chat_a))  # ignored!
            fd_ok.add_field("file", b"\x89PNG\r\n\x1a\nreal_png_bytes", filename="ok.png")
            r_ok_up = await self.client.post("/api/scheduler/upload-media", headers=owner_hdr, data=fd_ok)
            self.assertEqual(r_ok_up.status, 200)
            self.assertEqual((await r_ok_up.json())["file_id"], "fid_png_1")
            self.assertEqual(self.fake_bot.send_photo.await_args.kwargs["chat_id"], -100999888777)
            self.fake_bot.delete_message.assert_awaited_once_with(chat_id=-100999888777, message_id=901)

            # Logout revokes bearer token server-side immediately
            r_out = await self.client.post("/api/auth/logout", headers=owner_hdr)
            self.assertEqual(r_out.status, 200)
            r_after = await self.client.get("/api/auth/me", headers=owner_hdr)
            self.assertEqual(r_after.status, 401)

            # Missing DASHBOARD_ADMIN_SECRET blocks login (503) instead of exposing boot fallback
            saved_sec = os.environ.pop("DASHBOARD_ADMIN_SECRET", None)
            try:
                r_unconf = await self.client.post("/api/auth/login", json={"password": "anything"})
                self.assertEqual(r_unconf.status, 503)
            finally:
                if saved_sec is not None:
                    os.environ["DASHBOARD_ADMIN_SECRET"] = saved_sec

    async def test_full_dashboard_auth_gate_and_members_broadcast_protection(self):
        bot._CACHED_DASHBOARD_HTML = None
        html = bot.render_members_dashboard_html()
        self.assertLess(html.index('id="sched-auth-box"'), html.index('id="dashboard-main-wrap"'))
        self.assertIn('class="hidden"', html[html.index('id="dashboard-main-wrap"'):html.index('id="dashboard-main-wrap"') + 60])

        saved_mgr = bot.DASHBOARD_AUTH_MANAGER
        os.environ["DASHBOARD_ADMIN_SECRET"] = "test-super-secret-123"
        bot.DASHBOARD_AUTH_MANAGER = self.auth_mgr
        try:
            req_unauth = SimpleNamespace(headers={})
            res_mem_unauth = await bot.api_get_members_handler(req_unauth)
            self.assertEqual(res_mem_unauth.status, 401)
            res_bc_unauth = await bot.api_post_broadcast_handler(req_unauth)
            self.assertEqual(res_bc_unauth.status, 401)

            owner_tok = self.auth_mgr.issue_token("owner", uid=0)
            req_auth = SimpleNamespace(headers={"Authorization": f"Bearer {owner_tok}"}, query={})
            res_mem_ok = await bot.api_get_members_handler(req_auth)
            self.assertEqual(res_mem_ok.status, 200)
        finally:
            bot.DASHBOARD_AUTH_MANAGER = saved_mgr


class TestSchedulerAuditSecurityAndReliability(unittest.IsolatedAsyncioTestCase):
    def test_ssrf_and_url_security(self):
        self.assertEqual(validate_remote_media_url("https://cdn.example.com/pic.png"), "https://cdn.example.com/pic.png")
        for unsafe in [
            "http://127.0.0.1:10000/health",
            "http://localhost/secret",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.5/internal.png",
            "http://[::1]/loopback.png",
            "https://user:pass@example.com/pic.png",
            "file:///etc/passwd",
            "javascript:alert(1)",
        ]:
            self.assertIsNone(validate_remote_media_url(unsafe), msg=f"Should reject unsafe URL: {unsafe}")
            with self.assertRaises(Exception):
                MessageScheduleModel.model_validate({
                    "name": "BadURL",
                    "scope": "GROUP",
                    "chat_id": -1001,
                    "message": {"msg_type": "photo", "media_url": unsafe},
                })
        self.assertIsNone(validate_button_url("http://169.254.169.254/"))
        self.assertIsNone(validate_button_url("https://admin:secret@evil.com"))
        self.assertEqual(validate_button_url("@MyChannel"), "https://t.me/MyChannel")

    async def test_audit_version_cancellation_and_rate_limiting(self):
        mock_bot = MagicMock()
        mock_bot.id = 999
        sends = []

        async def _send_msg(**kw):
            sends.append(kw.get("text"))
            return SimpleNamespace(message_id=len(sends))

        mock_bot.send_message = AsyncMock(side_effect=_send_msg)
        eng = MessageSchedulerEngine(
            bot_provider=lambda: mock_bot,
            eligible_groups_provider=lambda: [-10011],
            global_rate_per_sec=10,
            group_rate_per_min=2,
            min_group_gap_sec=0.0,
        )
        with patch("database.service.DatabaseService.upsert_message_schedule", new=AsyncMock(return_value=True)), \
             patch("database.service.DatabaseService.delete_message_schedule", new=AsyncMock(return_value=True)), \
             patch("database.service.DatabaseService.upsert_schedule_state_background", new=MagicMock()), \
             patch("database.service.DatabaseService.insert_schedule_log_background", new=MagicMock()), \
             patch("database.service.DatabaseService.claim_schedule_state_lock", new=AsyncMock(return_value=True)):

            # Version bump / delete aborts RetryAfter wait instead of delivering stale payload
            mock_bot.send_message = AsyncMock(side_effect=TelegramRetryAfter(method=MagicMock(), message="wait", retry_after=1))
            s = await eng.create_schedule({
                "name": "Abortable",
                "scope": "GROUP",
                "chat_id": -10011,
                "active": True,
                "message": {"msg_type": "text", "text": "Old Text"},
            })
            task = asyncio.create_task(eng.execute_delivery(s["schedule_id"], -10011, trigger_type="DURATION"))
            await asyncio.sleep(0.05)
            await eng.update_schedule(s["schedule_id"], {"message": {"msg_type": "text", "text": "New Text"}})
            try:
                res = await task
                self.assertFalse(res["ok"])
            except asyncio.CancelledError:
                pass  # Cancelled cleanly during sleep!

            # Rate limiting kicks in when > group_rate_per_min
            mock_bot.send_message = AsyncMock(side_effect=_send_msg)
            await asyncio.gather(
                eng.execute_delivery(s["schedule_id"], -10011, trigger_type="DURATION"),
                eng.execute_delivery(s["schedule_id"], -10011, trigger_type="DURATION"),
            )
            # Trigger 3rd immediately -> should still be throttled or increment waits if > window
            eng._group_limiters[-10011]._window = 0.2
            await eng.execute_delivery(s["schedule_id"], -10011, trigger_type="DURATION")
            self.assertGreaterEqual(eng.get_stats()["rate_limit_waits"], 1)

    async def test_pin_message_toggle_execution_and_error_resilience(self):
        from message_scheduler.tg_ui import SCHED_DRAFTS, handle_scheduler_callback

        mock_bot = MagicMock()
        next_mid = 880

        async def _send_msg(**kwargs):
            nonlocal next_mid
            next_mid += 1
            return SimpleNamespace(message_id=next_mid)

        mock_bot.send_message = AsyncMock(side_effect=_send_msg)
        mock_bot.pin_chat_message = AsyncMock()
        eng = MessageSchedulerEngine(bot_provider=lambda: mock_bot, eligible_groups_provider=lambda: [-10099])

        with patch("message_scheduler.engine.DatabaseService.upsert_message_schedule_background"), \
             patch("message_scheduler.engine.DatabaseService.upsert_schedule_state_background"), \
             patch("message_scheduler.engine.DatabaseService.insert_schedule_log_background"):
            SCHED_DRAFTS.clear()
            q = MagicMock()
            q.from_user = SimpleNamespace(id=501)
            q.message = MagicMock()
            q.message.chat = SimpleNamespace(type="private", id=501)
            q.message.edit_text = AsyncMock()
            q.answer = AsyncMock()

            async def _auth(b, cid, uid, **kw):
                return True

            async def _title(b, cid):
                return "Pune Group"

            # Toggle Pin ON in Telegram draft UI
            q.data = "ms:dtog:-10099:pin"
            await handle_scheduler_callback(q, mock_bot, eng, _auth, _title, {})
            self.assertTrue(SCHED_DRAFTS[(501, -10099)]["pin_message"])
            edited_txt = q.message.edit_text.call_args.args[0]
            self.assertIn("Pin Message:", edited_txt)
            edited_kb = q.message.edit_text.call_args.kwargs["reply_markup"]
            btn_texts = [b.text for row in edited_kb.inline_keyboard for b in row]
            self.assertIn("📌 Pin: 🟢 ON", btn_texts)

            # Schedule with pin_message=True calls pin_chat_message silently
            s_pin = await eng.create_schedule({
                "name": "PinnedNotice",
                "scope": "GROUP",
                "chat_id": -10099,
                "active": True,
                "pin_message": True,
                "message": {"msg_type": "text", "text": "Pinned announcement"},
            })
            res_ok = await eng.execute_delivery(s_pin["schedule_id"], -10099, trigger_type="DURATION")
            self.assertTrue(res_ok["ok"])
            mock_bot.pin_chat_message.assert_awaited_once_with(
                chat_id=-10099, message_id=res_ok["message_ids"][0], disable_notification=True
            )

            # Pin failure due to missing permissions does not fail message delivery
            mock_bot.pin_chat_message = AsyncMock(side_effect=Exception("not enough rights to manage pinned messages"))
            res_noperm = await eng.execute_delivery(s_pin["schedule_id"], -10099, trigger_type="KEYWORD")
            self.assertTrue(res_noperm["ok"])

            # Default pin_message=False does not call pin_chat_message
            mock_bot.pin_chat_message = AsyncMock()
            s_nopin = await eng.create_schedule({
                "name": "NormalNotice",
                "scope": "GROUP",
                "chat_id": -10099,
                "active": True,
                "message": {"msg_type": "text", "text": "Unpinned"},
            })
            self.assertFalse(s_nopin["pin_message"])
            res_normal = await eng.execute_delivery(s_nopin["schedule_id"], -10099, trigger_type="DURATION")
            self.assertTrue(res_normal["ok"])
            mock_bot.pin_chat_message.assert_not_awaited()

    async def test_parallel_lock_rate_limit_and_concurrent_album_deletes(self):
        import time

        mock_bot = MagicMock()
        mock_bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=950))

        async def _delayed_delete(**kwargs):
            await asyncio.sleep(0.06)

        mock_bot.delete_message = AsyncMock(side_effect=_delayed_delete)
        # Semaphore=1 to prove Group A's DB lock + rate sleep do not hold semaphore and serialize uncontested work
        eng = MessageSchedulerEngine(
            bot_provider=lambda: mock_bot,
            eligible_groups_provider=lambda: [-10051, -10052],
            max_concurrency=1,
            min_group_gap_sec=0.0,
        )

        async def _slow_db_lock(sid, cid, owner, now_dt, exp_dt):
            await asyncio.sleep(0.06)
            return True

        with patch("message_scheduler.engine.DatabaseService.upsert_message_schedule_background"), \
             patch("message_scheduler.engine.DatabaseService.upsert_schedule_state_background"), \
             patch("message_scheduler.engine.DatabaseService.insert_schedule_log_background"), \
             patch("database.service.DatabaseService.claim_schedule_state_lock", new=AsyncMock(side_effect=_slow_db_lock)):
            s1 = await eng.create_schedule({
                "name": "AlbDel",
                "scope": "GROUP",
                "chat_id": -10051,
                "active": True,
                "delete_previous": True,
                "message": {"msg_type": "text", "text": "Hi"},
            })
            # Seed 4 previous album IDs -> concurrent delete should complete in ~0.06s, NOT 0.24s!
            eng._ensure_state(s1["schedule_id"], -10051, s1)["prev_message_ids"] = [1, 2, 3, 4]
            t0 = time.monotonic()
            res = await eng.execute_delivery(s1["schedule_id"], -10051, trigger_type="KEYWORD")
            elapsed = time.monotonic() - t0
            self.assertTrue(res["ok"])
            self.assertEqual(mock_bot.delete_message.await_count, 4)
            self.assertLess(elapsed, 0.20)

    async def test_auto_delete_pin_notification_mtproto_and_botapi_fallback(self):
        from message_scheduler.tg_ui import SCHED_DRAFTS, handle_scheduler_callback

        mock_bot = MagicMock()
        mock_bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=970))
        mock_bot.delete_message = AsyncMock()
        mock_bot.pin_chat_message = AsyncMock()

        mock_mtproto = MagicMock()
        mock_mtproto.is_configured = True
        mock_mtproto.pin_message_extract_notif = AsyncMock(return_value=(True, 971))

        eng = MessageSchedulerEngine(
            bot_provider=lambda: mock_bot,
            eligible_groups_provider=lambda: [-10099],
            mtproto_client=mock_mtproto,
        )

        with patch("message_scheduler.engine.DatabaseService.upsert_message_schedule_background"), \
             patch("message_scheduler.engine.DatabaseService.upsert_schedule_state_background"), \
             patch("message_scheduler.engine.DatabaseService.insert_schedule_log_background"):
            SCHED_DRAFTS.clear()
            q = MagicMock()
            q.from_user = SimpleNamespace(id=502)
            q.message = MagicMock()
            q.message.chat = SimpleNamespace(type="private", id=502)
            q.message.edit_text = AsyncMock()
            q.answer = AsyncMock()

            async def _auth(b, cid, uid, **kw):
                return True

            async def _title(b, cid):
                return "Pin Group"

            # Toggle Del Pin Notif ON in UI
            q.data = "ms:dtog:-10099:delpin"
            await handle_scheduler_callback(q, mock_bot, eng, _auth, _title, {})
            self.assertTrue(SCHED_DRAFTS[(502, -10099)]["delete_pin_notif"])
            btn_texts = [b.text for row in q.message.edit_text.call_args.kwargs["reply_markup"].inline_keyboard for b in row]
            self.assertIn("🧹 Del Pin Notif: 🟢 ON", btn_texts)

            # 1. With MTProto active, pin_message_extract_notif extracts service ID 971 and deletes it directly
            s_delpin = await eng.create_schedule({
                "name": "CleanPin",
                "scope": "GROUP",
                "chat_id": -10099,
                "active": True,
                "pin_message": True,
                "delete_pin_notif": True,
                "message": {"msg_type": "text", "text": "Silent Clean Pin"},
            })
            res = await eng.execute_delivery(s_delpin["schedule_id"], -10099, trigger_type="DURATION")
            self.assertTrue(res["ok"])
            mock_mtproto.pin_message_extract_notif.assert_awaited_once_with(
                chat_id=-10099, message_id=970, aiogram_bot=mock_bot
            )
            mock_bot.delete_message.assert_awaited_once_with(chat_id=-10099, message_id=971)
            mock_bot.pin_chat_message.assert_not_awaited()

            # 2. Without MTProto, falls back to pin_chat_message and marks cleanup target for F.pinned_message
            mock_mtproto.is_configured = False
            mock_bot.delete_message.reset_mock()
            res2 = await eng.execute_delivery(s_delpin["schedule_id"], -10099, trigger_type="DURATION")
            self.assertTrue(res2["ok"])
            mock_bot.pin_chat_message.assert_awaited_once_with(
                chat_id=-10099, message_id=970, disable_notification=True
            )
            self.assertTrue(eng.consume_pin_cleanup_target(-10099, 970))
            self.assertFalse(eng.consume_pin_cleanup_target(-10099, 970))


if __name__ == "__main__":
    unittest.main()
