import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.enums import ChatType
from telethon import errors, types as tl_types

import bot
from database.models import ChatSettingsModel, MentionScheduleModel
from mention_all import (
    DEFAULT_MENTION_EMOJI,
    RANDOM_EMOJI_MODE,
    RANDOM_MENTION_EMOJI_POOL,
    MTProtoBotClient,
    MentionAllManager,
    MentionMemberTarget,
    MentionScheduler,
    build_batch_message,
    extract_trigger_and_announcement,
    parse_mention_schedule_duration,
    redact_secrets,
    utf16_len,
    validate_mention_emoji,
)


def make_tl_user(
    uid: int,
    access_hash: int = 1001,
    first_name: str = "Member",
    username: str | None = None,
    is_bot: bool = False,
    deleted: bool = False,
):
    u = MagicMock()
    u.id = uid
    u.access_hash = access_hash
    u.first_name = first_name
    u.username = username
    u.bot = is_bot
    u.deleted = deleted
    return u


class FakeMTProtoClient:
    """In-memory mock MTProto client simulating Telethon participant streaming & message sends."""

    def __init__(self, participants_by_chat=None, bot_id=999000):
        self.participants_by_chat = participants_by_chat or {}
        self.reported_totals = {}
        self.bot_id = bot_id
        self.is_configured = True
        self.is_ready = True
        self.last_error = ""
        self.sent_messages = []
        self.send_side_effect = None

    async def ensure_connected(self) -> bool:
        return True

    async def resolve_chat_entity(self, chat_id: int, aiogram_bot=None):
        return chat_id

    async def iter_accessible_participants(self, chat_entity: int):
        users = list(self.participants_by_chat.get(chat_entity, []))
        total = self.reported_totals.get(chat_entity, len(users))
        for u in users:
            await asyncio.sleep(0)
            yield u, total

    async def send_message(
        self,
        chat_entity: int,
        message: str,
        formatting_entities=None,
        reply_to=None,
        link_preview: bool = True,
    ):
        if self.send_side_effect is not None:
            res = self.send_side_effect(chat_entity, message, formatting_entities, reply_to, link_preview)
            if asyncio.iscoroutine(res):
                await res
        self.sent_messages.append(
            {
                "chat_id": chat_entity,
                "message": message,
                "entities": list(formatting_entities or []),
                "reply_to": reply_to,
                "link_preview": link_preview,
            }
        )
        return SimpleNamespace(id=len(self.sent_messages))


class TestMentionFormattingAndParsing(unittest.TestCase):
    def test_trigger_parsing_all_cases_and_entities(self):
        # Case A: /all without arguments
        matched, ann, ents = extract_trigger_and_announcement("/all", None, "slash", "guardBot")
        self.assertTrue(matched)
        self.assertEqual(ann, "")
        self.assertEqual(ents, [])

        # /all@BotUsername vs /all@OtherBot
        matched_self, ann_self, _ = extract_trigger_and_announcement("/all@guardBot Hello", None, "slash", "guardBot")
        self.assertTrue(matched_self)
        self.assertEqual(ann_self, "Hello")
        matched_other, _, _ = extract_trigger_and_announcement("/all@OtherBot Hello", None, "slash", "guardBot")
        self.assertFalse(matched_other)

        # Case B: /all with custom text
        matched_b, ann_b, _ = extract_trigger_and_announcement(
            "/all Everyone please check today's announcement.", None, "slash", "guardBot"
        )
        self.assertTrue(matched_b)
        self.assertEqual(ann_b, "Everyone please check today's announcement.")
        self.assertNotIn("/all", ann_b)

        # Case C: /all with link
        matched_c, ann_c, _ = extract_trigger_and_announcement(
            "/all https://t.me/examplechannel", None, "slash", "guardBot"
        )
        self.assertTrue(matched_c)
        self.assertEqual(ann_c, "https://t.me/examplechannel")

        # Case D: @all with multiline text + link + bold entity
        raw_d = "@all Join our new channel!\nhttps://t.me/examplechannel"
        # "@all " is 5 UTF-16 units; "Join our new channel!" starts at offset 5 with length 21
        e_cmd = SimpleNamespace(type="mention", offset=0, length=4)
        e_bold = SimpleNamespace(type="bold", offset=5, length=21)
        matched_d, ann_d, ents_d = extract_trigger_and_announcement(raw_d, [e_cmd, e_bold], "at", "guardBot")
        self.assertTrue(matched_d)
        self.assertEqual(ann_d, "Join our new channel!\nhttps://t.me/examplechannel")
        self.assertNotIn("@all", ann_d)
        self.assertEqual(len(ents_d), 1)
        self.assertIsInstance(ents_d[0], tl_types.MessageEntityBold)
        self.assertEqual(ents_d[0].offset, 0)
        self.assertEqual(ents_d[0].length, 21)

    def test_emoji_batch_entities_utf16_no_names_or_ids(self):
        members = [
            MentionMemberTarget(user_id=1000 + i, access_hash=5000 + i, first_name=f"SecretName{i}", username=f"user{i}" if i % 2 else None)
            for i in range(10)
        ]
        # Verify members without usernames work cleanly with InputMessageEntityMentionName
        text, entities = build_batch_message(
            announcement_text="Join freeeee\nhttps://t.me/+example",
            announcement_entities=[tl_types.MessageEntityBold(offset=0, length=12)],
            members=members,
            mention_emoji="👊",
        )
        self.assertNotIn("SecretName", text)
        self.assertNotIn("user0", text)
        self.assertNotIn("1000", text)
        self.assertNotIn("@all", text)
        self.assertEqual(text.count("👊"), 10)
        self.assertEqual(utf16_len("👊"), 2)

        mention_ents = [e for e in entities if isinstance(e, tl_types.InputMessageEntityMentionName)]
        self.assertEqual(len(mention_ents), 10)
        for idx, ent in enumerate(mention_ents):
            self.assertEqual(ent.length, 2)
            # Extract UTF-16 slice back and assert exact emoji match
            u16_bytes = text.encode("utf-16-le")
            slice_str = u16_bytes[ent.offset * 2 : (ent.offset + ent.length) * 2].decode("utf-16-le")
            self.assertEqual(slice_str, "👊")
            self.assertEqual(ent.user_id.user_id, 1000 + idx)
            self.assertEqual(ent.user_id.access_hash, 5000 + idx)

    def test_schedule_duration_parser_and_emoji_validator(self):
        self.assertEqual(parse_mention_schedule_duration("30m"), 1800)
        self.assertEqual(parse_mention_schedule_duration("90m"), 5400)
        self.assertEqual(parse_mention_schedule_duration("3h"), 10800)
        self.assertEqual(parse_mention_schedule_duration("6h 30m"), 23400)
        self.assertEqual(parse_mention_schedule_duration("1d"), 86400)
        self.assertIsNone(parse_mention_schedule_duration("10s"))  # below 60s min
        self.assertIsNone(parse_mention_schedule_duration("abc"))
        self.assertIsNone(parse_mention_schedule_duration(""))

        self.assertEqual(validate_mention_emoji("🔥"), "🔥")
        self.assertEqual(validate_mention_emoji("random"), RANDOM_EMOJI_MODE)
        self.assertEqual(validate_mention_emoji("RANDOM"), RANDOM_EMOJI_MODE)
        self.assertIsNone(validate_mention_emoji("/all"))
        self.assertIsNone(validate_mention_emoji("hello world"))

        # Random emoji mode produces varied pool emojis with exact per-emoji UTF-16 entity offsets
        members = [MentionMemberTarget(user_id=2000 + i, access_hash=6000 + i) for i in range(10)]
        r_text, r_entities = build_batch_message(
            announcement_text="Heads up\nhttps://t.me/testchan",
            announcement_entities=[],
            members=members,
            mention_emoji=RANDOM_EMOJI_MODE,
        )
        r_mentions = [e for e in r_entities if isinstance(e, tl_types.InputMessageEntityMentionName)]
        self.assertEqual(len(r_mentions), 10)
        u16_bytes = r_text.encode("utf-16-le")
        for idx, ent in enumerate(r_mentions):
            sliced = u16_bytes[ent.offset * 2 : (ent.offset + ent.length) * 2].decode("utf-16-le")
            self.assertIn(sliced, RANDOM_MENTION_EMOJI_POOL)
            self.assertEqual(ent.length, utf16_len(sliced))
            self.assertEqual(ent.user_id.user_id, 2000 + idx)

    def test_db_model_roundtrip_and_secret_redaction(self):
        m = ChatSettingsModel(
            chat_id=-100123456,
            mention_all_enabled=True,
            mention_emoji="🔔",
            mention_link_preview=False,
            mention_cooldown_sec=60,
            mention_optout_ids=[111, 222],
        )
        mem = m.to_in_memory_dict()
        self.assertEqual(mem["mention_emoji"], "🔔")
        self.assertFalse(mem["mention_link_preview"])
        self.assertEqual(mem["mention_optout_ids"], [111, 222])
        restored = ChatSettingsModel.from_in_memory_dict(-100123456, "Test", mem)
        self.assertEqual(restored.mention_emoji, "🔔")
        self.assertFalse(restored.mention_link_preview)
        self.assertEqual(restored.mention_cooldown_sec, 60)

        sched = MentionScheduleModel(
            chat_id=-100123456,
            enabled=True,
            mode="recurring",
            interval_seconds=7200,
            announcement_text="Hello <b>Team</b>",
            creator_id=42,
        )
        self.assertEqual(sched.interval_seconds, 7200)
        self.assertEqual(redact_secrets("err token=SECRET_TOK hash=SECRET_HASH", "SECRET_TOK", "SECRET_HASH"),
                         "err token=[REDACTED_TOKEN] hash=[REDACTED_HASH]")

    def test_mtproto_client_rejects_non_bot_account(self):
        async def run():
            client = MTProtoBotClient(bot_token="123:ABC", api_id=12345, api_hash="hash123")
            fake_tl = MagicMock()
            fake_tl.is_connected.return_value = True
            fake_tl.connect = AsyncMock()
            fake_tl.is_user_authorized = AsyncMock(return_value=True)
            fake_tl.get_me = AsyncMock(return_value=SimpleNamespace(id=555, bot=False, username="personal_user"))
            fake_tl.disconnect = AsyncMock()

            with patch("mention_all.mtproto_client.TelegramClient", return_value=fake_tl):
                ok = await client.start()
            self.assertFalse(ok)
            self.assertIn("Bot account", client.last_error)
            fake_tl.disconnect.assert_awaited_once()

        asyncio.run(run())


class TestMentionAllEngineAndScheduler(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.chat_a = -100111000111
        self.chat_b = -100222000222
        bot.CHAT_SETTINGS.pop(self.chat_a, None)
        bot.CHAT_SETTINGS.pop(self.chat_b, None)

        self.aiogram_bot = MagicMock()
        self.aiogram_bot.id = 999000
        self.aiogram_bot.get_chat_member_count = AsyncMock(return_value=23)
        self.aiogram_bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=901))
        self.aiogram_bot.delete_message = AsyncMock()

    async def test_batches_of_10_filtering_duplicates_no_usernames_and_link_preview(self):
        # 23 eligible humans (mix with/without usernames), plus duplicate, bot, deleted, opt-out
        users = [make_tl_user(1000 + i, 2000 + i, f"User{i}", f"u{i}" if i % 2 == 0 else None) for i in range(23)]
        users.append(make_tl_user(1005, 2005, "DupUser"))          # duplicate ID
        users.append(make_tl_user(8001, 9001, "BotUser", is_bot=True))
        users.append(make_tl_user(8002, 9002, "DelUser", deleted=True))
        users.append(make_tl_user(8003, 9003, "OptOutUser"))
        bot.CHAT_SETTINGS[self.chat_a]["mention_optout_ids"] = [8003]
        bot.CHAT_SETTINGS[self.chat_a]["mention_emoji"] = "👊"
        bot.CHAT_SETTINGS[self.chat_a]["mention_link_preview"] = True

        fake_mt = FakeMTProtoClient({self.chat_a: users})
        fake_mt.reported_totals[self.chat_a] = 26
        mgr = MentionAllManager(
            mtproto=fake_mt,
            settings_provider=lambda cid: bot.CHAT_SETTINGS[cid],
            aiogram_bot_provider=lambda: self.aiogram_bot,
            batch_interval_sec=0.01,
        )

        ok, _ = await mgr.start_operation(
            chat_id=self.chat_a,
            initiator_id=777,
            announcement_text="Check this link\nhttps://t.me/example",
            chat_title="Group A",
        )
        self.assertTrue(ok)
        state = mgr.get_state(self.chat_a)
        await state.task

        self.assertEqual(state.status, "completed")
        self.assertEqual(state.eligible_count, 23)
        self.assertEqual(state.mentioned_count, 23)
        self.assertEqual(state.batches_completed, 3)

        # Verify exact batch sizes: 10, 10, 3
        batch_sizes = [len([e for e in m["entities"] if isinstance(e, tl_types.InputMessageEntityMentionName)]) for m in fake_mt.sent_messages]
        self.assertEqual(batch_sizes, [10, 10, 3])
        for m in fake_mt.sent_messages:
            self.assertTrue(m["link_preview"])
            self.assertIn("https://t.me/example", m["message"])

        # Verify disabling link preview disables native webpage preview
        bot.CHAT_SETTINGS[self.chat_a]["mention_link_preview"] = False
        fake_mt.sent_messages.clear()
        ok2, _ = await mgr.start_operation(
            chat_id=self.chat_a,
            initiator_id=777,
            announcement_text="https://t.me/example",
            bypass_cooldown=True,
        )
        self.assertTrue(ok2)
        await mgr.get_state(self.chat_a).task
        self.assertFalse(fake_mt.sent_messages[0]["link_preview"])

    async def test_reply_based_mentions_and_deleted_original_abort(self):
        users = [make_tl_user(1000 + i, 2000 + i) for i in range(12)]
        fake_mt = FakeMTProtoClient({self.chat_a: users})
        mgr = MentionAllManager(
            mtproto=fake_mt,
            settings_provider=lambda cid: bot.CHAT_SETTINGS[cid],
            aiogram_bot_provider=lambda: self.aiogram_bot,
            batch_interval_sec=0.01,
        )

        # Every batch must reply to the same original message ID 555
        ok, _ = await mgr.start_operation(
            chat_id=self.chat_a,
            initiator_id=777,
            announcement_text="Please check this carefully.",
            reply_to_msg_id=555,
            chat_title="Reply Group",
        )
        self.assertTrue(ok)
        await mgr.get_state(self.chat_a).task
        self.assertEqual(len(fake_mt.sent_messages), 2)
        self.assertTrue(all(m["reply_to"] == 555 for m in fake_mt.sent_messages))
        self.assertTrue(all("Please check this carefully." in m["message"] for m in fake_mt.sent_messages))

        # Deleted / inaccessible original message must safely abort and notify admin
        fake_mt.sent_messages.clear()
        def fail_deleted(*args, **kwargs):
            raise errors.MessageIdInvalidError(request=None)
        fake_mt.send_side_effect = fail_deleted
        ok2, _ = await mgr.start_operation(
            chat_id=self.chat_a,
            initiator_id=777,
            reply_to_msg_id=556,
            bypass_cooldown=True,
        )
        self.assertTrue(ok2)
        await mgr.get_state(self.chat_a).task
        st2 = mgr.get_state(self.chat_a)
        self.assertEqual(st2.status, "failed")
        self.assertIn("deleted", st2.error_message.lower())
        self.aiogram_bot.send_message.assert_awaited()

    async def test_instant_cancel_during_wait_and_multi_group_isolation(self):
        users_a = [make_tl_user(1000 + i, 2000 + i) for i in range(25)]
        users_b = [make_tl_user(3000 + i, 4000 + i) for i in range(15)]
        fake_mt = FakeMTProtoClient({self.chat_a: users_a, self.chat_b: users_b})
        mgr = MentionAllManager(
            mtproto=fake_mt,
            settings_provider=lambda cid: bot.CHAT_SETTINGS[cid],
            aiogram_bot_provider=lambda: self.aiogram_bot,
            batch_interval_sec=2.5,
        )

        ok_a, _ = await mgr.start_operation(self.chat_a, initiator_id=777, chat_title="Group A")
        ok_b, _ = await mgr.start_operation(self.chat_b, initiator_id=778, chat_title="Group B")
        self.assertTrue(ok_a and ok_b)

        # Prevent duplicate simultaneous operation in Group A
        dup_ok, dup_msg = await mgr.start_operation(self.chat_a, initiator_id=777, bypass_cooldown=True)
        self.assertFalse(dup_ok)
        self.assertIn("already running", dup_msg.lower())

        # Wait briefly so Batch 1 sends and Group A enters the 2.5s waiting interval
        await asyncio.sleep(0.05)
        cancelled, _ = await mgr.cancel_operation(self.chat_a)
        self.assertTrue(cancelled)
        self.assertEqual(mgr.get_state(self.chat_a).status, "cancelled")
        self.assertEqual(mgr.get_state(self.chat_a).batches_completed, 1)
        # Group B must remain untouched & running!
        self.assertTrue(mgr.is_running(self.chat_b))

        # Cancelling Group B cleans up; cancelling idle group returns False
        await mgr.cancel_operation(self.chat_b)
        idle_ok, _ = await mgr.cancel_operation(self.chat_a)
        self.assertFalse(idle_ok)

    async def test_flood_wait_handling_and_partial_access_reporting(self):
        users = [make_tl_user(1000 + i, 2000 + i) for i in range(12)]
        fake_mt = FakeMTProtoClient({self.chat_a: users})
        self.aiogram_bot.get_chat_member_count = AsyncMock(return_value=150)  # hidden/capped members

        calls = 0
        def raise_flood_once(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise errors.FloodWaitError(request=None, capture=1)

        fake_mt.send_side_effect = raise_flood_once
        mgr = MentionAllManager(
            mtproto=fake_mt,
            settings_provider=lambda cid: bot.CHAT_SETTINGS[cid],
            aiogram_bot_provider=lambda: self.aiogram_bot,
            batch_interval_sec=0.01,
        )

        slept = []
        orig_sleep = mgr._cancellable_sleep
        async def spy_sleep(sec):
            slept.append(sec)
            await orig_sleep(0.01)
        mgr._cancellable_sleep = spy_sleep

        await mgr.start_operation(self.chat_a, initiator_id=777, chat_title="Large Hidden Group")
        await mgr.get_state(self.chat_a).task

        st = mgr.get_state(self.chat_a)
        self.assertEqual(st.status, "completed")
        self.assertEqual(st.mentioned_count, 12)
        self.assertTrue(any(s >= 2 for s in slept))
        self.assertTrue(st.partial_access)
        dm_text = self.aiogram_bot.send_message.await_args.kwargs["text"]
        self.assertIn("Partial Access Notice", dm_text)

    async def test_scheduler_once_recurring_and_restart_recovery(self):
        users = [make_tl_user(1000 + i, 2000 + i) for i in range(5)]
        fake_mt = FakeMTProtoClient({self.chat_a: users, self.chat_b: users})
        mgr = MentionAllManager(
            mtproto=fake_mt,
            settings_provider=lambda cid: bot.CHAT_SETTINGS[cid],
            aiogram_bot_provider=lambda: self.aiogram_bot,
            batch_interval_sec=0.01,
        )
        sched = MentionScheduler(
            mention_manager=mgr,
            settings_provider=lambda cid: bot.CHAT_SETTINGS[cid],
            permission_validator=AsyncMock(return_value=True),
        )

        past_dt = datetime.now(timezone.utc) - timedelta(hours=5)
        db_docs = {
            self.chat_a: {
                "chat_id": self.chat_a,
                "enabled": True,
                "mode": "recurring",
                "interval_seconds": 3600,
                "announcement_text": "Recurring Check",
                "next_run_at": past_dt,
                "creator_id": 777,
            },
            self.chat_b: {
                "chat_id": self.chat_b,
                "enabled": True,
                "mode": "once",
                "interval_seconds": 60,
                "announcement_text": "One Time Check",
                "next_run_at": datetime.now(timezone.utc) + timedelta(seconds=60),
                "creator_id": 777,
            },
        }
        with patch.object(bot.DatabaseService, "load_mention_schedules", new=AsyncMock(return_value=db_docs)), \
             patch.object(bot.DatabaseService, "save_mention_schedule_background"):
            restored = await sched.restore_from_db()

        self.assertEqual(restored, 2)
        # Recurring schedule overdue by 5h must advance strictly into future (no burst!)
        self.assertGreater(sched.schedules[self.chat_a]["next_run_at"], datetime.now(timezone.utc))

        # Force-due chat_b one-time schedule & execute once
        sched.schedules[self.chat_b]["next_run_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
        with patch.object(bot.DatabaseService, "save_mention_schedule_background"):
            await sched._execute_due_schedule(self.chat_b)
        await mgr.get_state(self.chat_b).task
        self.assertFalse(sched.schedules[self.chat_b]["enabled"])  # one-time disables after run
        self.assertEqual(len(fake_mt.sent_messages), 1)
        self.assertIn("One Time Check", fake_mt.sent_messages[0]["message"])

        # Force-due chat_a recurring schedule while already running -> must skip without overlap!
        with patch.object(mgr, "is_running", return_value=True), \
             patch.object(mgr, "start_operation", new=AsyncMock()) as spy_start, \
             patch.object(bot.DatabaseService, "save_mention_schedule_background"):
            sched.schedules[self.chat_a]["next_run_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
            await sched._execute_due_schedule(self.chat_a)
            spy_start.assert_not_awaited()

    async def test_group_commands_auth_reply_dm_ui_and_optout(self):
        chat_id = self.chat_a
        fake_mt = FakeMTProtoClient({chat_id: [make_tl_user(501, 601)]})
        mgr = MentionAllManager(
            mtproto=fake_mt,
            settings_provider=lambda cid: bot.CHAT_SETTINGS[cid],
            aiogram_bot_provider=lambda: self.aiogram_bot,
            batch_interval_sec=0.01,
        )

        # 1. Unauthorized regular member cannot trigger /all, @all, or /cancel
        unauth_msg = MagicMock()
        unauth_msg.chat.id = chat_id
        unauth_msg.chat.title = "Test Chat"
        unauth_msg.from_user = MagicMock(id=4444, is_bot=False)
        unauth_msg.sender_chat = None
        unauth_msg.text = "/all hello"
        unauth_msg.caption = None
        unauth_msg.entities = []
        unauth_msg.reply_to_message = None
        unauth_msg.answer = AsyncMock()

        with patch.object(bot, "check_admin_rights", new=AsyncMock(return_value=False)), \
             patch.object(bot, "send_ephemeral", new=AsyncMock()) as spy_eph, \
             patch.object(bot, "MENTION_MANAGER", mgr):
            await bot.handle_cmd_mention_all(unauth_msg, self.aiogram_bot)
            spy_eph.assert_awaited_once()
            self.assertFalse(mgr.is_running(chat_id))

        # 2. Authorized admin reply-based /all preserves reply_to and ignores forum_topic_created stub
        admin_msg = MagicMock()
        admin_msg.chat.id = chat_id
        admin_msg.chat.title = "Test Chat"
        admin_msg.from_user = MagicMock(id=1111, is_bot=False)
        admin_msg.sender_chat = None
        admin_msg.text = "/all Please read!"
        admin_msg.caption = None
        admin_msg.entities = []
        admin_msg.is_topic_message = True
        admin_msg.message_thread_id = 70
        admin_msg.reply_to_message = MagicMock(message_id=888, forum_topic_created=None)
        admin_msg.delete = AsyncMock()

        with patch.object(bot, "check_admin_rights", new=AsyncMock(return_value=True)), \
             patch.object(bot, "wipe_trigger", new=AsyncMock()), \
             patch.object(bot, "MENTION_MANAGER", mgr):
            await bot.handle_cmd_mention_all(admin_msg, self.aiogram_bot)
            await mgr.get_state(chat_id).task
        self.assertEqual(fake_mt.sent_messages[-1]["reply_to"], 888)

        # 3. Member /optout & /optin
        opt_msg = MagicMock()
        opt_msg.chat.id = chat_id
        opt_msg.chat.title = "Test Chat"
        opt_msg.from_user = MagicMock(id=3003, first_name="OptUser", is_bot=False)
        with patch.object(bot, "wipe_trigger", new=AsyncMock()), \
             patch.object(bot, "send_ephemeral", new=AsyncMock()), \
             patch.object(bot.DatabaseService, "save_settings_background"):
            await bot.handle_mention_optout(opt_msg, self.aiogram_bot)
            self.assertIn(3003, bot.CHAT_SETTINGS[chat_id]["mention_optout_ids"])
            await bot.handle_mention_optin(opt_msg, self.aiogram_bot)
            self.assertNotIn(3003, bot.CHAT_SETTINGS[chat_id]["mention_optout_ids"])

        # 4. Page 1 Mention-All placement + Page 2 2-column layout + DM Mention-All Submenu
        p1_kb = bot.generate_settings_page1_keyboard(chat_id, is_dm=True)
        p1_cbs = [b.callback_data for row in p1_kb.inline_keyboard for b in row]
        self.assertIn(f"dm:menu:mentionall:{chat_id}", p1_cbs)

        p2_kb = bot.generate_settings_page2_keyboard(chat_id, is_dm=True)
        p2_rows = p2_kb.inline_keyboard
        for r in p2_rows[:6]:
            self.assertEqual(len(r), 2)
        self.assertEqual([b.text for b in p2_rows[6]], ["📏 Message length"])
        self.assertEqual([b.text for b in p2_rows[7]], ["📅 Message Scheduler"])

        ma_text, ma_kb = bot.render_submenu("mentionall", "Test Chat", bot.CHAT_SETTINGS[chat_id], chat_id, True)
        ma_labels = [b.text for row in ma_kb.inline_keyboard for b in row]
        self.assertIn("📢 Start Mention All", ma_labels)
        self.assertIn("📝 Mention With Message", ma_labels)
        self.assertIn("🛑 Cancel Mentioning", ma_labels)
        self.assertIn("⏰ Auto Mention Schedule", ma_labels)
        self.assertIn("😀 Mention Emoji", ma_labels)
        self.assertIn("🔔 Notification Preferences", ma_labels)
        self.assertIn("📊 Operation Status", ma_labels)
        self.assertIn("🔙 Back", ma_labels)

        # Clicking ms_toggle on recurring schedule opens confirmation before enabling
        q_toggle = MagicMock()
        q_toggle.data = f"dm:ms_toggle:{chat_id}"
        q_toggle.from_user = MagicMock(id=1111)
        q_toggle.message = MagicMock(chat=MagicMock(type=ChatType.PRIVATE), message_id=9, sender_chat=None)
        q_toggle.message.edit_text = AsyncMock()
        q_toggle.answer = AsyncMock()
        with patch.object(bot, "check_can_setup_bot", new=AsyncMock(return_value=True)), \
             patch.object(bot, "get_cached_chat_title", new=AsyncMock(return_value="Test Chat")):
            await bot.handle_settings_callback(q_toggle, self.aiogram_bot)
        self.assertIn("Confirm Recurring Auto Mention Schedule", q_toggle.message.edit_text.await_args.args[0])

    async def test_audit_fixes_floodwait_exhaustion_spam_bypass_and_session_fallback(self):
        # 1. FloodWait exhaustion must mark operation failed (never silently report success)
        users = [make_tl_user(1000 + i, 2000 + i) for i in range(5)]
        fake_mt = FakeMTProtoClient({self.chat_a: users})
        def always_flood(*args, **kwargs):
            raise errors.FloodWaitError(request=None, capture=1)
        fake_mt.send_side_effect = always_flood

        mgr = MentionAllManager(
            mtproto=fake_mt,
            settings_provider=lambda cid: bot.CHAT_SETTINGS[cid],
            aiogram_bot_provider=lambda: self.aiogram_bot,
            batch_interval_sec=0.01,
        )
        mgr._cancellable_sleep = AsyncMock()
        await mgr.start_operation(self.chat_a, initiator_id=777, bypass_cooldown=True)
        await mgr.get_state(self.chat_a).task
        st = mgr.get_state(self.chat_a)
        self.assertEqual(st.status, "failed")
        self.assertEqual(st.mentioned_count, 0)
        self.assertIn("floodwait", st.error_message.lower())

        # 2. Unauthorized '@all https://spam.com' must still run through anti-spam interceptor
        spam_msg = MagicMock()
        spam_msg.chat.id = self.chat_a
        spam_msg.chat.title = "Test Chat"
        spam_msg.from_user = MagicMock(id=4444, is_bot=False, username="spammer", full_name="Spammer")
        spam_msg.sender_chat = None
        spam_msg.text = "@all https://spam.example.com"
        spam_msg.caption = None
        spam_msg.entities = []
        spam_msg.reply_to_message = None

        with patch.object(bot, "check_admin_rights", new=AsyncMock(return_value=False)), \
             patch.object(bot, "message_media_and_link_interceptor", new=AsyncMock()) as spy_mod, \
             patch.object(bot, "send_ephemeral", new=AsyncMock()):
            await bot.handle_at_mention_all_text(spam_msg, self.aiogram_bot)
            spy_mod.assert_awaited_once_with(spam_msg, self.aiogram_bot)

        # 3. SQLite 'database is locked' during MTProto start falls back cleanly to MemorySession
        client = MTProtoBotClient(bot_token="123:ABC", api_id=12345, api_hash="hash123")
        fake_mem_tl = MagicMock()
        fake_mem_tl.is_connected.return_value = True
        fake_mem_tl.connect = AsyncMock()
        fake_mem_tl.is_user_authorized = AsyncMock(return_value=True)
        fake_mem_tl.get_me = AsyncMock(return_value=SimpleNamespace(id=123, bot=True, username="testbot"))

        call_num = 0
        def fake_tl_ctor(*args, **kwargs):
            nonlocal call_num
            call_num += 1
            if call_num == 1:
                raise Exception("database is locked")
            return fake_mem_tl

        with patch("mention_all.mtproto_client.TelegramClient", side_effect=fake_tl_ctor):
            ok = await client.start()
        self.assertTrue(ok)
        self.assertEqual(client.bot_id, 123)

        # 4. Prune idle states cleanly bounds memory
        for idx in range(5):
            mgr._states[-1009000 - idx] = bot.MENTION_MANAGER.get_state(self.chat_a) or st
        pruned = mgr.prune_idle_states(max_entries=2)
        self.assertGreaterEqual(pruned, 3)

    async def test_dm_random_emoji_option_and_start_mention_all_input(self):
        chat_id = self.chat_a
        admin_id = 1111
        bot.CHAT_SETTINGS[chat_id] = bot.DEFAULT_CHAT_CONFIG.copy()
        self.assertEqual(bot.DEFAULT_CHAT_CONFIG["mention_emoji"], RANDOM_EMOJI_MODE)
        self.assertEqual(ChatSettingsModel(chat_id=chat_id).mention_emoji, RANDOM_EMOJI_MODE)
        bot.PENDING_CUSTOM_INPUT.clear()
        bot.PENDING_MENTION_CONFIRM.clear()

        fake_mt = FakeMTProtoClient({chat_id: [make_tl_user(100 + i, first_name=f"M{i}") for i in range(4)]})
        mgr = MentionAllManager(
            mtproto=fake_mt,
            settings_provider=lambda cid: bot.CHAT_SETTINGS[cid],
            aiogram_bot_provider=lambda: self.aiogram_bot,
            batch_interval_sec=0.01,
        )

        # 1. DM Mention Emoji menu offers Random Emoji preset and activates 'random' mode
        me_txt, me_kb = bot.render_submenu("maemoji", "Test Chat", bot.CHAT_SETTINGS[chat_id], chat_id, True)
        me_cbs = [b.callback_data for row in me_kb.inline_keyboard for b in row]
        self.assertIn(f"dm:ma_emoji:random:{chat_id}", me_cbs)

        q_rand = MagicMock()
        q_rand.data = f"dm:ma_emoji:random:{chat_id}"
        q_rand.from_user = MagicMock(id=admin_id)
        q_rand.message = MagicMock(chat=MagicMock(type=ChatType.PRIVATE), message_id=20, sender_chat=None)
        q_rand.message.edit_text = AsyncMock()
        q_rand.answer = AsyncMock()

        with patch.object(bot, "check_can_setup_bot", new=AsyncMock(return_value=True)), \
             patch.object(bot, "check_admin_rights", new=AsyncMock(return_value=True)):
            await bot.handle_settings_callback(q_rand, self.aiogram_bot)
            self.assertEqual(bot.CHAT_SETTINGS[chat_id]["mention_emoji"], RANDOM_EMOJI_MODE)

            # 2. Clicking 'Start Mention All' in DM prompts for text/link/content input & sets PENDING_CUSTOM_INPUT
            q_start = MagicMock()
            q_start.data = f"dm:ma_start:{chat_id}"
            q_start.from_user = MagicMock(id=admin_id)
            q_start.message = MagicMock(chat=MagicMock(type=ChatType.PRIVATE), message_id=21, sender_chat=None)
            q_start.message.edit_text = AsyncMock()
            q_start.message.answer = AsyncMock()
            q_start.answer = AsyncMock()
            await bot.handle_settings_callback(q_start, self.aiogram_bot)
            self.assertEqual(bot.PENDING_CUSTOM_INPUT.get(admin_id), (chat_id, "ma_msg"))
            prompt_kb = q_start.message.edit_text.await_args.kwargs["reply_markup"]
            prompt_cbs = [b.callback_data for row in prompt_kb.inline_keyboard for b in row]
            self.assertIn(f"dm:ma_start_now:{chat_id}", prompt_cbs)

            # 3. Sending text + link in DM deletes bot's previous DM message and sends confirmation card
            bot.LAST_DM_SETTINGS_MSG[admin_id] = 777
            dm_msg = MagicMock()
            dm_msg.chat = MagicMock(type=ChatType.PRIVATE, id=admin_id)
            dm_msg.from_user = MagicMock(id=admin_id, full_name="Admin")
            dm_msg.text = "Important update!\nhttps://t.me/examplegroup"
            dm_msg.caption = None
            dm_msg.entities = []
            dm_msg.delete = AsyncMock()
            await bot.handle_dm_custom_text(dm_msg, self.aiogram_bot)

            self.aiogram_bot.delete_message.assert_awaited_with(chat_id=admin_id, message_id=777)
            dm_msg.delete.assert_not_awaited()
            confirm_kb = self.aiogram_bot.send_message.await_args.kwargs["reply_markup"]
            confirm_cb = confirm_kb.inline_keyboard[0][0].callback_data
            self.assertTrue(confirm_cb.startswith("dm:ma_confirm:"))

            q_conf = MagicMock()
            q_conf.data = confirm_cb
            q_conf.from_user = MagicMock(id=admin_id)
            q_conf.message = MagicMock(chat=MagicMock(type=ChatType.PRIVATE), message_id=22, sender_chat=None)
            q_conf.message.edit_text = AsyncMock()
            q_conf.answer = AsyncMock()
            with patch.object(bot, "MENTION_MANAGER", mgr):
                await bot.handle_settings_callback(q_conf, self.aiogram_bot)
                await mgr.get_state(chat_id).task

            sent = fake_mt.sent_messages[-1]
            self.assertIn("Important update!", sent["message"])
            self.assertIn("https://t.me/examplegroup", sent["message"])
            self.assertEqual(len(sent["entities"]), 4)
            u16 = sent["message"].encode("utf-16-le")
            for ent in sent["entities"]:
                ch = u16[ent.offset * 2 : (ent.offset + ent.length) * 2].decode("utf-16-le")
                self.assertIn(ch, RANDOM_MENTION_EMOJI_POOL)


if __name__ == "__main__":
    unittest.main()
