import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.types import ChatMemberAdministrator, ChatMemberMember, ChatMemberOwner, User
from telethon import errors as tl_errors

import bot
from database.models import AuthorizedAdminModel, ChatSettingsModel, ProfileExemptionModel
from database.service import DatabaseService
from profile_checks import (
    AuthorizationService,
    ProfileInspectionService,
    ProfileSnapshot,
    extract_bio_links,
    resolve_combined_profile_punishment,
)


def _make_user(uid: int, first_name: str = "User", username: str | None = None, is_bot: bool = False) -> User:
    return User(id=uid, is_bot=is_bot, first_name=first_name, username=username)


def _make_group_message(
    chat_id: int,
    user: User,
    text: str = "hello",
    message_id: int = 100,
    sender_chat_id: int | None = None,
    reply_user: User | None = None,
) -> MagicMock:
    msg = MagicMock()
    msg.chat = SimpleNamespace(id=chat_id, type=ChatType.SUPERGROUP, title="Test Group", username=None)
    msg.from_user = user
    msg.sender_chat = SimpleNamespace(id=sender_chat_id) if sender_chat_id is not None else None
    msg.text = text
    msg.caption = None
    msg.entities = []
    msg.caption_entities = []
    msg.message_id = message_id
    msg.forward_origin = None
    msg.forward_from = None
    msg.forward_from_chat = None
    msg.quote = None
    msg.sticker = None
    msg.photo = None
    msg.animation = None
    msg.document = None
    msg.voice = None
    msg.audio = None
    msg.video = None
    if reply_user is not None:
        msg.reply_to_message = SimpleNamespace(from_user=reply_user, message_id=message_id - 1)
    else:
        msg.reply_to_message = None
    msg.delete = AsyncMock()
    msg.answer = AsyncMock(return_value=SimpleNamespace(delete=AsyncMock()))
    msg.reply = AsyncMock(return_value=SimpleNamespace(delete=AsyncMock()))
    return msg


def _make_callback(chat_id: int, user_id: int, data: str, is_dm: bool = True) -> MagicMock:
    q = MagicMock()
    q.data = data
    q.from_user = _make_user(user_id, "Caller")
    q.answer = AsyncMock()
    q.message = MagicMock()
    q.message.chat = SimpleNamespace(id=user_id if is_dm else chat_id, type=ChatType.PRIVATE if is_dm else ChatType.SUPERGROUP)
    q.message.sender_chat = None
    q.message.message_id = 555
    q.message.edit_text = AsyncMock()
    q.message.answer = AsyncMock()
    return q


def _reset_bot_state(chat_ids=()):
    for cid in chat_ids:
        bot.CHAT_SETTINGS[cid] = deepcopy(bot.DEFAULT_CHAT_CONFIG)
        bot.WARN_CACHE.pop(cid, None)
        bot.WARN_TIMESTAMPS.pop(cid, None)
        bot.PROFILE_EXEMPTIONS_CACHE.pop(cid, None)
        bot.AUTHORIZED_ADMINS_CACHE.pop(cid, None)
    bot.ADMIN_CACHE.clear()
    bot.PENDING_CUSTOM_INPUT.clear()
    bot.EXEMPT_DEFAULT_TYPE.clear()
    bot.EXEMPT_SEARCH_FILTERS.clear()
    bot._PROCESSED_PROFILE_MSG_IDS.clear()
    bot._HYDRATED_EXEMPTION_CHATS.clear()
    bot._HYDRATED_SETTINGS_CHATS.clear()
    bot._LAST_DM_SENT_TS.clear()
    bot._LAST_GROUP_WELCOME_TS.clear()
    bot._LAST_GROUP_GOODBYE_TS.clear()
    for t in list(bot._PENDING_CAPTCHA_TASKS.values()):
        if not t.done():
            t.cancel()
    bot._PENDING_CAPTCHA_TASKS.clear()
    bot.PROFILE_INSPECTOR.clear_cache()


class TestBioLinkExtraction(unittest.TestCase):
    def test_detects_urls_invites_tme_and_bare_domains(self):
        bio = "Join https://t.me/+abcXYZ123 or telegram.me/mychan & visit promo-site.io/deal and http://example.org"
        links = extract_bio_links(bio)
        self.assertIn("https://t.me/+abcXYZ123", links)
        self.assertIn("telegram.me/mychan", links)
        self.assertIn("promo-site.io/deal", links)
        self.assertIn("http://example.org", links)

    def test_no_false_positives_on_emails_or_ordinary_text(self):
        self.assertEqual(extract_bio_links("Contact me at alice@gmail.com or bob@company.co.uk!"), [])
        self.assertEqual(extract_bio_links("Python v3.11 developer. Building bots, music..."), [])
        self.assertEqual(extract_bio_links("Version 2.0 is out. No links here!"), [])
        self.assertEqual(extract_bio_links(""), [])
        self.assertEqual(extract_bio_links(None), [])


class TestProfileChecksAndPunishments(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.chat_a = -100111222333
        self.chat_b = -100444555666
        _reset_bot_state([self.chat_a, self.chat_b])

        self.fake_bot = MagicMock()
        self.fake_bot.id = 999000
        self.fake_bot.get_me = AsyncMock(return_value=SimpleNamespace(id=999000, username="ManagerBot"))
        self.fake_bot.get_chat = AsyncMock(return_value=SimpleNamespace(id=1, bio=None, personal_chat=None))
        self.fake_bot.get_chat_member = AsyncMock(
            side_effect=lambda chat_id, user_id: ChatMemberMember(user=_make_user(user_id))
        )
        self.fake_bot.delete_message = AsyncMock()
        self.fake_bot.send_message = AsyncMock()
        self.fake_bot.restrict_chat_member = AsyncMock()
        self.fake_bot.ban_chat_member = AsyncMock()
        self.fake_bot.unban_chat_member = AsyncMock()

    async def test_toggles_and_independent_detection(self):
        user = _make_user(1001, "Alice")
        s = bot.CHAT_SETTINGS[self.chat_a]
        s["check_bio_links"] = False
        s["check_connected_channel"] = False

        # Neither enabled -> inspector should not even be called
        with patch.object(bot.PROFILE_INSPECTOR, "get_profile", new=AsyncMock()) as mock_get:
            res = await bot.verify_member_profile_on_message(_make_group_message(self.chat_a, user, message_id=1), self.fake_bot)
            self.assertFalse(res)
            mock_get.assert_not_awaited()

        # Enable only Connected Channel; user has bio link only -> no violation
        s["check_connected_channel"] = True
        with patch.object(
            bot.PROFILE_INSPECTOR,
            "get_profile",
            new=AsyncMock(return_value=ProfileSnapshot(
                user_id=1001, bio_available=True, bio_text="https://t.me/promo", channel_available=True, personal_channel_id=None
            )),
        ):
            res = await bot.verify_member_profile_on_message(_make_group_message(self.chat_a, user, message_id=2), self.fake_bot)
            self.assertFalse(res)
            self.fake_bot.delete_message.assert_not_awaited()

        # Connected channel present -> detected and punished independently
        with patch.object(
            bot.PROFILE_INSPECTOR,
            "get_profile",
            new=AsyncMock(return_value=ProfileSnapshot(
                user_id=1001, bio_available=True, bio_text="Clean bio", channel_available=True, personal_channel_id=777888
            )),
        ):
            res = await bot.verify_member_profile_on_message(_make_group_message(self.chat_a, user, message_id=3), self.fake_bot)
            self.assertTrue(res)
            self.fake_bot.delete_message.assert_awaited_once()
            self.assertEqual(bot.WARN_CACHE[self.chat_a][1001], 1)

    async def test_separate_punishments_and_durations(self):
        s = bot.CHAT_SETTINGS[self.chat_a]
        s["check_bio_links"] = True
        s["check_connected_channel"] = True
        s["bio_links_punishment"] = "mute"
        s["bio_links_punishment_duration"] = 1800
        s["connected_channel_punishment"] = "delete"

        user_bio = _make_user(2001, "BioViolator")
        with patch.object(
            bot.PROFILE_INSPECTOR,
            "get_profile",
            new=AsyncMock(return_value=ProfileSnapshot(
                user_id=2001, bio_available=True, bio_text="Visit https://spam.example", channel_available=True, personal_channel_id=None
            )),
        ):
            await bot.verify_member_profile_on_message(_make_group_message(self.chat_a, user_bio, message_id=10), self.fake_bot)
            self.fake_bot.restrict_chat_member.assert_awaited_once()
            self.fake_bot.delete_message.assert_not_awaited()  # action is mute without delete

        user_chan = _make_user(2002, "ChanViolator")
        self.fake_bot.restrict_chat_member.reset_mock()
        with patch.object(
            bot.PROFILE_INSPECTOR,
            "get_profile",
            new=AsyncMock(return_value=ProfileSnapshot(
                user_id=2002, bio_available=True, bio_text="Clean", channel_available=True, personal_channel_id=888999
            )),
        ):
            await bot.verify_member_profile_on_message(_make_group_message(self.chat_a, user_chan, message_id=11), self.fake_bot)
            self.fake_bot.delete_message.assert_awaited_once()
            self.fake_bot.restrict_chat_member.assert_not_awaited()

    async def test_combined_violations_no_duplicate_warn_or_delete(self):
        s = bot.CHAT_SETTINGS[self.chat_a]
        s["check_bio_links"] = True
        s["check_connected_channel"] = True
        s["bio_links_punishment"] = "delete_warn"
        s["connected_channel_punishment"] = "delete_warn"

        user = _make_user(2003, "BothViolator")
        with patch.object(
            bot.PROFILE_INSPECTOR,
            "get_profile",
            new=AsyncMock(return_value=ProfileSnapshot(
                user_id=2003, bio_available=True, bio_text="t.me/spam", channel_available=True, personal_channel_id=555666
            )),
        ):
            await bot.verify_member_profile_on_message(_make_group_message(self.chat_a, user, message_id=20), self.fake_bot)
            self.assertEqual(self.fake_bot.delete_message.await_count, 1)
            self.assertEqual(bot.WARN_CACHE[self.chat_a][2003], 1)

        # Also test strongest punishment resolution directly
        do_del, act, dur, reason = resolve_combined_profile_punishment(True, "delete_warn", 300, True, "ban", 7200)
        self.assertTrue(do_del)
        self.assertEqual(act, "ban")
        self.assertEqual(dur, 7200)
        self.assertIn("Bio Links", reason)
        self.assertIn("Connected Channel", reason)

    async def test_warning_ceiling_and_expiry_integration(self):
        s = bot.CHAT_SETTINGS[self.chat_a]
        s["warn_limit"] = 3
        s["warn_action"] = "ban"
        s["warn_duration"] = 3600
        s["warn_expiry"] = 60
        s["check_bio_links"] = True
        s["bio_links_punishment"] = "warn"

        # Pre-seed 2 active warnings (2/3)
        user = _make_user(2004, "NearCeiling")
        bot.WARN_CACHE[self.chat_a][2004] = 2
        bot.WARN_TIMESTAMPS[self.chat_a][2004] = time.time()

        with patch.object(
            bot.PROFILE_INSPECTOR,
            "get_profile",
            new=AsyncMock(return_value=ProfileSnapshot(
                user_id=2004, bio_available=True, bio_text="https://promo.io", channel_available=False
            )),
        ):
            await bot.verify_member_profile_on_message(_make_group_message(self.chat_a, user, message_id=30), self.fake_bot)
            # Reached 3/3 -> warn counter resets and ban executes
            self.assertEqual(bot.WARN_CACHE[self.chat_a][2004], 0)
            self.fake_bot.ban_chat_member.assert_awaited_once()

        # Expired prior warn -> count restarts at 1 instead of banning
        bot.WARN_CACHE[self.chat_a][2004] = 2
        bot.WARN_TIMESTAMPS[self.chat_a][2004] = time.time() - 120
        self.fake_bot.ban_chat_member.reset_mock()
        with patch.object(
            bot.PROFILE_INSPECTOR,
            "get_profile",
            new=AsyncMock(return_value=ProfileSnapshot(
                user_id=2004, bio_available=True, bio_text="https://promo.io", channel_available=False
            )),
        ):
            await bot.verify_member_profile_on_message(_make_group_message(self.chat_a, user, message_id=31), self.fake_bot)
            self.assertEqual(bot.WARN_CACHE[self.chat_a][2004], 1)
            self.fake_bot.ban_chat_member.assert_not_awaited()

    async def test_free_commands_individual_isolation_and_spam_non_bypass(self):
        owner = _make_user(10, "Owner")
        target = _make_user(3001, "Target", username="targetuser")
        self.fake_bot.get_chat_member = AsyncMock(
            side_effect=lambda chat_id, user_id: (
                ChatMemberOwner(user=owner, is_anonymous=False)
                if user_id == 10
                else ChatMemberMember(user=_make_user(user_id))
            )
        )
        bot.CHAT_SETTINGS[self.chat_a]["check_bio_links"] = True
        bot.CHAT_SETTINGS[self.chat_a]["check_connected_channel"] = True
        bot.CHAT_SETTINGS[self.chat_b]["check_bio_links"] = True
        bot.CHAT_SETTINGS[self.chat_b]["check_connected_channel"] = True

        # /free (reply) sets exempt_media=True so user can send stickers/images/media even when blocked,
        # EXCEPT links (including caption text_link entities) and Group B remains isolated!
        bot.CHAT_SETTINGS[self.chat_a]["block_sticker"] = True
        bot.CHAT_SETTINGS[self.chat_a]["block_photo"] = True
        bot.CHAT_SETTINGS[self.chat_a]["block_links"] = True
        bot.CHAT_SETTINGS[self.chat_b]["block_sticker"] = True

        msg_stk_blocked = _make_group_message(self.chat_a, target, text="", message_id=420)
        msg_stk_blocked.sticker = SimpleNamespace(file_unique_id="stk1")
        with patch.object(bot.PROFILE_INSPECTOR, "get_profile", new=AsyncMock(return_value=ProfileSnapshot(user_id=3001, bio_available=True, bio_text="Clean", channel_available=False))):
            await bot.message_media_and_link_interceptor(msg_stk_blocked, self.fake_bot)
        msg_stk_blocked.delete.assert_awaited_once()

        await bot.handle_profile_exemption_commands(
            _make_group_message(self.chat_a, owner, text="/free", message_id=43, reply_user=target),
            SimpleNamespace(command="free", args=""),
            self.fake_bot,
        )
        self.assertTrue(bot.PROFILE_EXEMPTIONS_CACHE[self.chat_a][3001]["exempt_media"])
        self.assertFalse(bot.PROFILE_EXEMPTIONS_CACHE[self.chat_a][3001]["exempt_bio_links"])
        self.assertNotIn(3001, bot.PROFILE_EXEMPTIONS_CACHE.get(self.chat_b, {}))

        msg_stk_free = _make_group_message(self.chat_a, target, text="", message_id=430)
        msg_stk_free.sticker = SimpleNamespace(file_unique_id="stk2")
        with patch.object(bot.PROFILE_INSPECTOR, "get_profile", new=AsyncMock(return_value=ProfileSnapshot(user_id=3001, bio_available=True, bio_text="Clean", channel_available=False))):
            await bot.message_media_and_link_interceptor(msg_stk_free, self.fake_bot)
        msg_stk_free.delete.assert_not_awaited()

        # Group B still blocks stickers from the same user (strict group isolation)
        msg_stk_b = _make_group_message(self.chat_b, target, text="", message_id=431)
        msg_stk_b.sticker = SimpleNamespace(file_unique_id="stk3")
        with patch.object(bot.PROFILE_INSPECTOR, "get_profile", new=AsyncMock(return_value=ProfileSnapshot(user_id=3001, bio_available=True, bio_text="Clean", channel_available=False))):
            await bot.message_media_and_link_interceptor(msg_stk_b, self.fake_bot)
        msg_stk_b.delete.assert_awaited_once()

        # /free MUST NOT exempt link sending (even a hyperlink inside a media caption!)
        msg_photo_link = _make_group_message(self.chat_a, target, text="", message_id=432)
        msg_photo_link.photo = [SimpleNamespace(file_unique_id="p1")]
        msg_photo_link.caption = "Check this out"
        msg_photo_link.caption_entities = [SimpleNamespace(type="text_link", url="https://promo.io")]
        await bot.message_media_and_link_interceptor(msg_photo_link, self.fake_bot)
        msg_photo_link.delete.assert_awaited_once()

        # Unrelated moderation (e.g. banned word) is NOT bypassed even when freed
        bot.CHAT_SETTINGS[self.chat_a]["banned_words_enabled"] = True
        bot.CHAT_SETTINGS[self.chat_a]["banned_words"] = ["scamcoin"]
        msg_word = _make_group_message(self.chat_a, target, text="buy scamcoin now", message_id=44)
        await bot.message_media_and_link_interceptor(msg_word, self.fake_bot)
        msg_word.delete.assert_awaited_once()

        # /free bio (reply and @username) exempts BOTH Bio Links and Connected Channel while preserving exempt_media
        bot.USERNAME_CACHE["targetuser"] = (3001, "Target")
        await bot.handle_profile_exemption_commands(
            _make_group_message(self.chat_a, owner, text="/free bio", message_id=46, reply_user=target),
            SimpleNamespace(command="free", args="bio"),
            self.fake_bot,
        )
        self.assertTrue(bot.PROFILE_EXEMPTIONS_CACHE[self.chat_a][3001]["exempt_media"])
        self.assertTrue(bot.PROFILE_EXEMPTIONS_CACHE[self.chat_a][3001]["exempt_bio_links"])
        self.assertTrue(bot.PROFILE_EXEMPTIONS_CACHE[self.chat_a][3001]["exempt_connected_channel"])

        with patch.object(
            bot.PROFILE_INSPECTOR,
            "get_profile",
            new=AsyncMock(return_value=ProfileSnapshot(
                user_id=3001, bio_available=True, bio_text="t.me/spam", channel_available=True, personal_channel_id=1234
            )),
        ):
            self.assertFalse(await bot.verify_member_profile_on_message(_make_group_message(self.chat_a, target, message_id=461), self.fake_bot))
            # In Group B (no exemption), bio link / connected channel STILL triggers!
            self.assertTrue(await bot.verify_member_profile_on_message(_make_group_message(self.chat_b, target, message_id=462), self.fake_bot))

        # /unfree @targetuser bio removes bio & channel exemptions while keeping exempt_media
        await bot.handle_profile_exemption_commands(
            _make_group_message(self.chat_a, owner, text="/unfree @targetuser bio", message_id=48),
            SimpleNamespace(command="unfree", args="@targetuser bio"),
            self.fake_bot,
        )
        self.assertTrue(bot.PROFILE_EXEMPTIONS_CACHE[self.chat_a][3001]["exempt_media"])
        self.assertFalse(bot.PROFILE_EXEMPTIONS_CACHE[self.chat_a][3001]["exempt_bio_links"])
        self.assertFalse(bot.PROFILE_EXEMPTIONS_CACHE[self.chat_a][3001]["exempt_connected_channel"])

        # /unfree (reply) removes all exemptions cleanly
        await bot.handle_profile_exemption_commands(
            _make_group_message(self.chat_a, owner, text="/unfree", message_id=49, reply_user=target),
            SimpleNamespace(command="unfree", args=""),
            self.fake_bot,
        )
        self.assertNotIn(3001, bot.PROFILE_EXEMPTIONS_CACHE.get(self.chat_a, {}))

    async def test_big_group_welcome_goodbye_captcha_isolation_and_channel_block(self):
        from aiogram.exceptions import TelegramBadRequest

        new_user = _make_user(7100, "BigGroupJoiner", username="bigjoiner")
        bot.CHAT_TITLES[self.chat_a] = "Big Supergroup A"
        bot.CHAT_TITLES[self.chat_b] = "Group B"
        sa = bot.CHAT_SETTINGS[self.chat_a]
        sb = bot.CHAT_SETTINGS[self.chat_b]
        sa["welcome_enabled"] = True
        sa["welcome_msg"] = "Welcome {mention} ({username}) to <b>{chat_title}</b> <broken"
        sa["welcome_pm_enabled"] = True
        sa["goodbye_enabled"] = True
        sa["captcha_mode"] = "button"
        sa["captcha_timeout"] = 60
        sa["block_channels"] = True

        # Group B has welcome OFF and block_channels OFF -> strict isolation
        sb["welcome_enabled"] = False
        sb["block_channels"] = False

        # Simulate HTML parse error on first send_message call, succeeding on plain-text fallback
        async def _send_side_effect(**kwargs):
            if kwargs.get("parse_mode") is not None and "<broken" in kwargs.get("text", ""):
                raise TelegramBadRequest(method=MagicMock(), message="can't parse entities")
            return SimpleNamespace(message_id=880)

        self.fake_bot.send_message = AsyncMock(side_effect=_send_side_effect)

        # 1. Big group join via chat_member ONLY (no new_chat_members message!)
        join_evt = SimpleNamespace(
            chat=SimpleNamespace(id=self.chat_a, type=ChatType.SUPERGROUP, title="Big Supergroup A"),
            old_chat_member=SimpleNamespace(status=ChatMemberStatus.LEFT),
            new_chat_member=SimpleNamespace(status=ChatMemberStatus.MEMBER, user=new_user),
        )
        await bot.handle_chat_member_updated(join_evt, self.fake_bot)

        sent_texts = [call.kwargs["text"] for call in self.fake_bot.send_message.await_args_list]
        self.assertTrue(any("Big Supergroup A" in t and "@bigjoiner" in t for t in sent_texts))
        self.assertTrue(any("Verification Required" in t for t in sent_texts))
        self.fake_bot.restrict_chat_member.assert_awaited_once()
        self.assertIn((self.chat_a, 7100), bot._PENDING_CAPTCHA_TASKS)

        # 2. If new_chat_members ALSO arrives for the same join in Group A, it is deduplicated (no duplicate welcome!)
        before_cnt = self.fake_bot.send_message.await_count
        svc_msg = _make_group_message(self.chat_a, new_user, message_id=950)
        svc_msg.new_chat_members = [new_user]
        svc_msg.left_chat_member = None
        await bot.handle_service_messages(svc_msg, self.fake_bot)
        self.assertEqual(self.fake_bot.send_message.await_count, before_cnt)

        # 3. Unmuting an existing RESTRICTED member (is_member=True -> MEMBER) must NOT trigger welcome!
        unmute_evt = SimpleNamespace(
            chat=SimpleNamespace(id=self.chat_b, type=ChatType.SUPERGROUP, title="Group B"),
            old_chat_member=SimpleNamespace(status=ChatMemberStatus.RESTRICTED, is_member=True),
            new_chat_member=SimpleNamespace(status=ChatMemberStatus.MEMBER, user=new_user),
        )
        sb["welcome_enabled"] = True
        sb["welcome_pm_enabled"] = True
        await bot.handle_chat_member_updated(unmute_evt, self.fake_bot)
        self.assertEqual(self.fake_bot.send_message.await_count, before_cnt)

        # 4. Real join in Group B sends Group B's welcome independently
        join_evt_b = SimpleNamespace(
            chat=SimpleNamespace(id=self.chat_b, type=ChatType.SUPERGROUP, title="Group B"),
            old_chat_member=SimpleNamespace(status=ChatMemberStatus.LEFT),
            new_chat_member=SimpleNamespace(status=ChatMemberStatus.MEMBER, user=new_user),
        )
        await bot.handle_chat_member_updated(join_evt_b, self.fake_bot)
        self.assertGreater(self.fake_bot.send_message.await_count, before_cnt)

        # 5. Big group leave via chat_member triggers Goodbye and cancels pending captcha task
        before_leave = self.fake_bot.send_message.await_count
        leave_evt = SimpleNamespace(
            chat=SimpleNamespace(id=self.chat_a, type=ChatType.SUPERGROUP, title="Big Supergroup A"),
            old_chat_member=SimpleNamespace(status=ChatMemberStatus.MEMBER),
            new_chat_member=SimpleNamespace(status=ChatMemberStatus.LEFT, user=new_user),
        )
        await bot.handle_chat_member_updated(leave_evt, self.fake_bot)
        self.assertGreater(self.fake_bot.send_message.await_count, before_leave)
        self.assertNotIn((self.chat_a, 7100), bot._PENDING_CAPTCHA_TASKS)

        # 6. External Channel sender (@Channel_Bot is_bot=True) blocked in Group A, allowed in Group B & auto-forward
        chan_bot_user = _make_user(136817688, "Channel", is_bot=True)
        ch_msg_a = _make_group_message(self.chat_a, chan_bot_user, text="channel ad", message_id=960, sender_chat_id=-100999888)
        ch_msg_a.is_automatic_forward = False
        await bot.message_media_and_link_interceptor(ch_msg_a, self.fake_bot)
        ch_msg_a.delete.assert_awaited_once()

        ch_msg_autofwd = _make_group_message(self.chat_a, chan_bot_user, text="linked channel post", message_id=961, sender_chat_id=-100999888)
        ch_msg_autofwd.is_automatic_forward = True
        await bot.message_media_and_link_interceptor(ch_msg_autofwd, self.fake_bot)
        ch_msg_autofwd.delete.assert_not_awaited()

        ch_msg_b = _make_group_message(self.chat_b, chan_bot_user, text="channel post", message_id=962, sender_chat_id=-100999888)
        ch_msg_b.is_automatic_forward = False
        await bot.message_media_and_link_interceptor(ch_msg_b, self.fake_bot)
        ch_msg_b.delete.assert_not_awaited()

        # 7. DM group switcher clears stale PENDING_CUSTOM_INPUT from previous group
        owner = _make_user(10, "Owner")
        self.fake_bot.get_chat_member = AsyncMock(return_value=ChatMemberOwner(user=owner, is_anonymous=False))
        bot.PENDING_CUSTOM_INPUT[10] = (self.chat_a, "welcome")
        q_switch = _make_callback(self.chat_b, 10, f"dmgroup:{self.chat_b}")
        await bot.handle_dm_select_group(q_switch, self.fake_bot)
        self.assertNotIn(10, bot.PENDING_CUSTOM_INPUT)

    async def test_links_forwarded_setting_and_restricted_senders(self):
        owner = _make_user(10, "Owner")
        ord_admin = _make_user(20, "OrdAdmin")
        auth_admin = _make_user(30, "AuthAdmin")
        anon_admin = _make_user(50, "AnonAdmin")
        regular = _make_user(40, "Regular")
        roles = {
            10: ChatMemberOwner(user=owner, is_anonymous=False),
            20: MagicMock(
                spec=ChatMemberAdministrator,
                user=ord_admin, is_anonymous=False, can_restrict_members=True,
                can_delete_messages=True, can_promote_members=True, can_pin_messages=True,
                can_invite_users=True, can_change_info=False,
            ),
            30: MagicMock(
                spec=ChatMemberAdministrator,
                user=auth_admin, is_anonymous=False, can_restrict_members=True,
                can_delete_messages=True, can_promote_members=False, can_pin_messages=True,
                can_invite_users=True, can_change_info=False,
            ),
            50: MagicMock(
                spec=ChatMemberAdministrator,
                user=anon_admin, is_anonymous=True, can_restrict_members=False,
                can_delete_messages=False, can_promote_members=False, can_pin_messages=False,
                can_invite_users=False, can_change_info=False,
            ),
            40: ChatMemberMember(user=regular),
        }
        self.fake_bot.get_chat_member = AsyncMock(side_effect=lambda chat_id, user_id: roles[user_id])
        bot.AUTHORIZED_ADMINS_CACHE[self.chat_a][30] = {"chat_id": self.chat_a, "user_id": 30, "can_delegate": False}

        # Links menu shows Forwarded button and DM callback toggles block_forwarding
        links_kb = bot.generate_links_keyboard(self.chat_a, is_dm=True)
        links_cbs = [b.callback_data for row in links_kb.inline_keyboard for b in row]
        self.assertIn(f"dm:links_forwarded:{self.chat_a}", links_cbs)

        q_fwd = _make_callback(self.chat_a, 10, f"dm:links_forwarded:{self.chat_a}")
        await bot.handle_settings_callback(q_fwd, self.fake_bot)
        self.assertTrue(bot.CHAT_SETTINGS[self.chat_a]["block_forwarding"])

        bot.CHAT_SETTINGS[self.chat_a]["check_bio_links"] = False
        bot.CHAT_SETTINGS[self.chat_a]["check_connected_channel"] = False

        def _fwd_msg(sender: User, mid: int):
            m = _make_group_message(self.chat_a, sender, text="Forwarded post", message_id=mid)
            m.forward_origin = SimpleNamespace(date=123456)
            return m

        # Regular member & ordinary Telegram admin -> auto-deleted
        m_reg = _fwd_msg(regular, 801)
        await bot.message_media_and_link_interceptor(m_reg, self.fake_bot)
        m_reg.delete.assert_awaited_once()

        m_ord = _fwd_msg(ord_admin, 802)
        await bot.message_media_and_link_interceptor(m_ord, self.fake_bot)
        m_ord.delete.assert_awaited_once()

        # Owner, Added Admin (/addadmin), and Anonymous Admin -> allowed to forward
        for idx, allowed_u in enumerate((owner, auth_admin, anon_admin), start=803):
            m_ok = _fwd_msg(allowed_u, idx)
            await bot.message_media_and_link_interceptor(m_ok, self.fake_bot)
            m_ok.delete.assert_not_awaited()

    async def test_admin_exemptions_and_telegram_restriction_handling(self):
        admin_user = _make_user(4001, "RegularAdmin")
        self.fake_bot.get_chat_member = AsyncMock(
            return_value=MagicMock(
                spec=ChatMemberAdministrator,
                user=admin_user, is_anonymous=False, can_restrict_members=True,
                can_delete_messages=True, can_promote_members=False, can_pin_messages=True,
                can_invite_users=True, can_change_info=False,
            )
        )
        s = bot.CHAT_SETTINGS[self.chat_a]
        s["check_bio_links"] = True
        s["allow_admin_bio_links"] = True

        with patch.object(bot.PROFILE_INSPECTOR, "get_profile", new=AsyncMock()) as mock_get:
            res = await bot.verify_member_profile_on_message(_make_group_message(self.chat_a, admin_user, message_id=50), self.fake_bot)
            self.assertFalse(res)
            mock_get.assert_not_awaited()

        # Disable admin exemption & Telegram rejects restricting an admin -> handled gracefully without demote
        s["allow_admin_bio_links"] = False
        s["bio_links_punishment"] = "ban"
        self.fake_bot.ban_chat_member = AsyncMock(side_effect=RuntimeError("Bad Request: user is an administrator of the chat"))
        self.fake_bot.promote_chat_member = AsyncMock()
        with patch.object(
            bot.PROFILE_INSPECTOR,
            "get_profile",
            new=AsyncMock(return_value=ProfileSnapshot(
                user_id=4001, bio_available=True, bio_text="https://mychannel.com", channel_available=False
            )),
        ):
            res = await bot.verify_member_profile_on_message(_make_group_message(self.chat_a, admin_user, message_id=51), self.fake_bot)
            self.assertFalse(res)
            self.fake_bot.promote_chat_member.assert_not_awaited()  # Never auto-demote

    async def test_authorization_hierarchy_delegation_and_demotion_invalidation(self):
        owner = _make_user(10, "Owner")
        ord_admin = _make_user(20, "OrdAdmin")
        auth_admin = _make_user(30, "AuthAdmin", username="authadmin")
        plain_user = _make_user(40, "PlainUser")
        roles = {
            10: ChatMemberOwner(user=owner, is_anonymous=False),
            20: MagicMock(
                spec=ChatMemberAdministrator,
                user=ord_admin, is_anonymous=False, can_restrict_members=True,
                can_delete_messages=True, can_promote_members=True, can_pin_messages=True,
                can_invite_users=True, can_change_info=False,
            ),
            30: MagicMock(
                spec=ChatMemberAdministrator,
                user=auth_admin, is_anonymous=False, can_restrict_members=True,
                can_delete_messages=True, can_promote_members=False, can_pin_messages=True,
                can_invite_users=True, can_change_info=False,
            ),
            40: ChatMemberMember(user=plain_user),
        }
        self.fake_bot.get_chat_member = AsyncMock(side_effect=lambda chat_id, user_id: roles[user_id])

        # Owner allowed (group & DM)
        self.assertTrue(await bot.check_can_setup_bot(self.fake_bot, self.chat_a, 10, is_dm=True))
        # Ordinary Telegram admin DENIED MANAGER setup
        self.assertFalse(await bot.check_can_setup_bot(self.fake_bot, self.chat_a, 20, is_dm=True))
        # Verified anonymous admin allowed in group ONLY, rejected for unrelated channel & 777000 & DM
        self.assertTrue(await bot.check_can_setup_bot(self.fake_bot, self.chat_a, 1087968824, sender_chat_id=self.chat_a, is_dm=False))
        self.assertFalse(await bot.check_can_setup_bot(self.fake_bot, self.chat_a, 1087968824, sender_chat_id=-100999888, is_dm=False))
        self.assertFalse(await bot.check_can_setup_bot(self.fake_bot, self.chat_a, 777000, is_dm=False))
        self.assertFalse(await bot.check_can_setup_bot(self.fake_bot, self.chat_a, 1087968824, sender_chat_id=self.chat_a, is_dm=True))

        # Cannot /addadmin an ordinary member
        await bot.handle_addadmin_command(
            _make_group_message(self.chat_a, owner, text="/addadmin", reply_user=plain_user),
            SimpleNamespace(command="addadmin", args=""),
            self.fake_bot,
        )
        self.assertNotIn(40, bot.AUTHORIZED_ADMINS_CACHE.get(self.chat_a, {}))

        # Owner /addadmin Telegram admin 30 -> succeeds in chat_a, isolated from chat_b
        await bot.handle_addadmin_command(
            _make_group_message(self.chat_a, owner, text="/addadmin", reply_user=auth_admin),
            SimpleNamespace(command="addadmin", args=""),
            self.fake_bot,
        )
        self.assertIn(30, bot.AUTHORIZED_ADMINS_CACHE[self.chat_a])
        self.assertTrue(await bot.check_can_setup_bot(self.fake_bot, self.chat_a, 30, is_dm=True))
        self.assertFalse(await bot.check_can_setup_bot(self.fake_bot, self.chat_b, 30, is_dm=True))

        # Without delegation, 30 cannot execute /addadmin or change delegation policy
        self.assertFalse(await bot.AUTH_SERVICE.can_manage_authorized_admins(self.fake_bot, self.chat_a, 30, is_dm=True))
        q_priv = _make_callback(self.chat_a, 30, f"dm:authdeleg_policy:{self.chat_a}")
        await bot.handle_settings_callback(q_priv, self.fake_bot)
        self.assertFalse(bot.CHAT_SETTINGS[self.chat_a]["admin_delegation_enabled"])

        # Enable owner delegation + grant 30 can_delegate -> 30 can /addadmin 20, cannot remove owner
        bot.CHAT_SETTINGS[self.chat_a]["admin_delegation_enabled"] = True
        bot.AUTHORIZED_ADMINS_CACHE[self.chat_a][30]["can_delegate"] = True
        self.assertTrue(await bot.AUTH_SERVICE.can_manage_authorized_admins(self.fake_bot, self.chat_a, 30, is_dm=True))
        await bot.handle_remadmin_command(
            _make_group_message(self.chat_a, auth_admin, text="/remadmin", reply_user=owner),
            SimpleNamespace(command="remadmin", args=""),
            self.fake_bot,
        )
        self.assertTrue(await bot.check_can_setup_bot(self.fake_bot, self.chat_a, 10))

        # Ordinary admin callback in DM must be rejected immediately
        q_unauth = _make_callback(self.chat_a, 20, f"dm:toggle:check_bio_links:{self.chat_a}:checks")
        await bot.handle_settings_callback(q_unauth, self.fake_bot)
        self.assertTrue(bot.CHAT_SETTINGS[self.chat_a]["check_bio_links"])  # unchanged

        # Automatic invalidation when 30 is demoted in Telegram!
        roles[30] = ChatMemberMember(user=auth_admin)
        bot.AUTH_SERVICE.invalidate_admin_cache(self.chat_a, 30)
        self.assertFalse(await bot.check_can_setup_bot(self.fake_bot, self.chat_a, 30, is_dm=True))
        self.assertNotIn(30, bot.AUTHORIZED_ADMINS_CACHE.get(self.chat_a, {}))

    async def test_anonymous_admin_has_full_owner_equivalent_dm_settings_access(self):
        anon_personal = _make_user(50, "AnonPersonal", username="anon_personal")
        ordinary_target = _make_user(51, "PromoteTarget", username="promotable")
        roles = {
            50: MagicMock(
                spec=ChatMemberAdministrator,
                user=anon_personal, is_anonymous=True, can_restrict_members=False,
                can_delete_messages=False, can_promote_members=False, can_pin_messages=False,
                can_invite_users=False, can_change_info=False,
            ),
            51: MagicMock(
                spec=ChatMemberAdministrator,
                user=ordinary_target, is_anonymous=False, can_restrict_members=True,
                can_delete_messages=True, can_promote_members=False, can_pin_messages=True,
                can_invite_users=True, can_change_info=False,
            ),
        }
        self.fake_bot.get_chat_member = AsyncMock(side_effect=lambda chat_id, user_id: roles[user_id])

        # 1. Anonymous admin sees group in DM Manage Settings & /settings and opens full Settings Hub
        q_manage = _make_callback(self.chat_a, 50, "dm:manage_settings", is_dm=True)
        await bot.handle_dm_manage_settings(q_manage, self.fake_bot)
        self.assertTrue(q_manage.message.edit_text.await_count >= 1)
        edit_text_arg = q_manage.message.edit_text.await_args.args[0]
        self.assertIn("Your Managed Groups", edit_text_arg)

        q_select = _make_callback(self.chat_a, 50, f"dmgroup:{self.chat_a}", is_dm=True)
        await bot.handle_dm_select_group(q_select, self.fake_bot)
        self.assertIn("Select one of the settings", q_select.message.edit_text.await_args.args[0])

        # 2. Anonymous admin in DM holds full owner-level powers: delegation policy, /addadmin, /remadmin, settings
        self.assertTrue(await bot.check_can_setup_bot(self.fake_bot, self.chat_a, 50, is_dm=True))
        self.assertTrue(await bot.AUTH_SERVICE.can_manage_delegation_policy(self.fake_bot, self.chat_a, 50, is_dm=True))
        self.assertTrue(await bot.AUTH_SERVICE.can_manage_authorized_admins(self.fake_bot, self.chat_a, 50, is_dm=True))

        await bot.handle_settings_callback(_make_callback(self.chat_a, 50, f"dm:authdeleg_policy:{self.chat_a}"), self.fake_bot)
        self.assertTrue(bot.CHAT_SETTINGS[self.chat_a]["admin_delegation_enabled"])

        await bot.handle_settings_callback(_make_callback(self.chat_a, 50, f"dm:cust:authadd:{self.chat_a}"), self.fake_bot)
        pm_add = MagicMock()
        pm_add.chat = SimpleNamespace(id=50, type=ChatType.PRIVATE)
        pm_add.from_user = anon_personal
        pm_add.forward_origin = None
        pm_add.forward_from = None
        pm_add.text = "51"
        pm_add.answer = AsyncMock()
        await bot.handle_dm_custom_text(pm_add, self.fake_bot)
        self.assertIn(51, bot.AUTHORIZED_ADMINS_CACHE[self.chat_a])

        await bot.handle_settings_callback(_make_callback(self.chat_a, 50, f"dm:authdelg:{self.chat_a}:51:0"), self.fake_bot)
        self.assertTrue(bot.AUTHORIZED_ADMINS_CACHE[self.chat_a][51]["can_delegate"])

        await bot.handle_settings_callback(_make_callback(self.chat_a, 50, f"dm:authrem:{self.chat_a}:51:0"), self.fake_bot)
        self.assertNotIn(51, bot.AUTHORIZED_ADMINS_CACHE[self.chat_a])

        # 3. Cache invalidates immediately if is_anonymous is revoked while remaining ChatMemberStatus.ADMINISTRATOR
        event = SimpleNamespace(
            chat=SimpleNamespace(id=self.chat_a, type=ChatType.SUPERGROUP, title="Test Group"),
            old_chat_member=SimpleNamespace(status=ChatMemberStatus.ADMINISTRATOR, user=anon_personal),
            new_chat_member=SimpleNamespace(status=ChatMemberStatus.ADMINISTRATOR, user=anon_personal),
        )
        roles[50] = MagicMock(
            spec=ChatMemberAdministrator,
            user=anon_personal, is_anonymous=False, can_restrict_members=True,
            can_delete_messages=True, can_promote_members=False, can_pin_messages=True,
            can_invite_users=True, can_change_info=False,
        )
        await bot.handle_chat_member_updated(event, self.fake_bot)
        self.assertFalse(await bot.check_can_setup_bot(self.fake_bot, self.chat_a, 50, is_dm=True))

    async def test_dm_submenus_and_custom_inputs(self):
        owner = _make_user(10, "Owner")
        self.fake_bot.get_chat_member = AsyncMock(return_value=ChatMemberOwner(user=owner, is_anonymous=False))

        # Render all 7 profile check menus and verify EVERY callback_data stays within Telegram's 64-byte limit
        for sub in ("checks", "biopunish", "chanpunish", "adminexempt", "exemptmembers", "authadmins", "profmsgs"):
            txt, kb = bot.render_submenu(sub, "Group A", bot.CHAT_SETTINGS[self.chat_a], self.chat_a, is_dm=True)
            self.assertTrue(len(txt) > 10)
            self.assertTrue(len(kb.inline_keyboard) >= 2)
            for row in kb.inline_keyboard:
                if sub == "checks":
                    self.assertLessEqual(len(row), 2)
                for btn in row:
                    if btn.callback_data:
                        self.assertLessEqual(
                            len(btn.callback_data.encode("utf-8")),
                            64,
                            f"callback_data exceeds Telegram 64-byte limit: {btn.callback_data}",
                        )
        _, checks_kb = bot.render_submenu("checks", "Group A", bot.CHAT_SETTINGS[self.chat_a], self.chat_a, is_dm=True)
        self.assertTrue(any(len(r) == 2 for r in checks_kb.inline_keyboard))

        # Administrator Exemptions menu open & toggle both switches end-to-end
        q_admex_menu = _make_callback(self.chat_a, 10, f"dm:menu:adminexempt:{self.chat_a}")
        await bot.handle_settings_callback(q_admex_menu, self.fake_bot)
        self.assertIn("Administrator Exemptions", q_admex_menu.message.edit_text.await_args.args[0])
        await bot.handle_settings_callback(_make_callback(self.chat_a, 10, f"dm:admex:bio:{self.chat_a}"), self.fake_bot)
        self.assertFalse(bot.CHAT_SETTINGS[self.chat_a]["allow_admin_bio_links"])
        await bot.handle_settings_callback(_make_callback(self.chat_a, 10, f"dm:admex:chan:{self.chat_a}"), self.fake_bot)
        self.assertFalse(bot.CHAT_SETTINGS[self.chat_a]["allow_admin_connected_channels"])

        # Configure bio punishment + custom duration via DM callbacks and custom text
        await bot.handle_settings_callback(_make_callback(self.chat_a, 10, f"dm:setbp:delete_mute:{self.chat_a}"), self.fake_bot)
        self.assertEqual(bot.CHAT_SETTINGS[self.chat_a]["bio_links_punishment"], "delete_mute")
        await bot.handle_settings_callback(_make_callback(self.chat_a, 10, f"dm:cust:biopunish_dur:{self.chat_a}"), self.fake_bot)
        pm_msg = MagicMock()
        pm_msg.chat = SimpleNamespace(id=10, type=ChatType.PRIVATE)
        pm_msg.from_user = owner
        pm_msg.text = "2h"
        pm_msg.answer = AsyncMock()
        await bot.handle_dm_custom_text(pm_msg, self.fake_bot)
        self.assertEqual(bot.CHAT_SETTINGS[self.chat_a]["bio_links_punishment_duration"], 7200)

        # Exemptions pagination, search filter, and type toggle in DM
        for i in range(6):
            bot.PROFILE_EXEMPTIONS_CACHE[self.chat_a][700 + i] = {
                "chat_id": self.chat_a,
                "user_id": 700 + i,
                "exempt_bio_links": True,
                "exempt_connected_channel": False,
                "user_name": f"ExemptMember{i}",
            }
        txt_p1 = bot.format_exemptmembers_text("Group A", bot.CHAT_SETTINGS[self.chat_a], self.chat_a, page=1, viewer_id=10)
        self.assertIn("Page 2/2", txt_p1)
        await bot.handle_settings_callback(_make_callback(self.chat_a, 10, f"dm:exmemtype:{self.chat_a}:700:0"), self.fake_bot)
        self.assertTrue(bot.PROFILE_EXEMPTIONS_CACHE[self.chat_a][700]["exempt_connected_channel"])
        await bot.handle_settings_callback(_make_callback(self.chat_a, 10, f"dm:exrem:{self.chat_a}:700:0"), self.fake_bot)
        self.assertNotIn(700, bot.PROFILE_EXEMPTIONS_CACHE[self.chat_a])

        # Every DM bot response (/help, /cancel, arbitrary admin msg) auto-deletes only the bot's own above message
        msg_counter = [100]
        def _next_msg(*args, **kwargs):
            msg_counter[0] += 1
            return SimpleNamespace(message_id=msg_counter[0])
        self.fake_bot.send_message = AsyncMock(side_effect=_next_msg)
        self.fake_bot.delete_message.reset_mock()

        bot.LAST_DM_SETTINGS_MSG[10] = 555
        help_msg = MagicMock(chat=SimpleNamespace(id=10, type=ChatType.PRIVATE), from_user=owner, delete=AsyncMock())
        await bot.handle_help(help_msg, self.fake_bot)
        self.fake_bot.delete_message.assert_awaited_with(chat_id=10, message_id=555)
        help_msg.delete.assert_not_awaited()
        self.assertEqual(bot.LAST_DM_SETTINGS_MSG[10], 101)

        cancel_msg = MagicMock(chat=SimpleNamespace(id=10, type=ChatType.PRIVATE), from_user=owner, delete=AsyncMock())
        await bot.handle_dm_cancel_input(cancel_msg, self.fake_bot)
        self.fake_bot.delete_message.assert_awaited_with(chat_id=10, message_id=101)
        cancel_msg.delete.assert_not_awaited()
        self.assertEqual(bot.LAST_DM_SETTINGS_MSG[10], 102)

        any_dm_msg = MagicMock(chat=SimpleNamespace(id=10, type=ChatType.PRIVATE), from_user=owner, text="hi", delete=AsyncMock())
        await bot.handle_dm_custom_text(any_dm_msg, self.fake_bot)
        self.fake_bot.delete_message.assert_awaited_with(chat_id=10, message_id=102)
        any_dm_msg.delete.assert_not_awaited()
        self.assertEqual(bot.LAST_DM_SETTINGS_MSG[10], 103)

    async def test_custom_bio_and_channel_reply_messages_and_autodelete(self):
        owner = _make_user(10, "Owner")
        violator = _make_user(6100, "PromoUser", username="promouser")
        self.fake_bot.get_chat_member = AsyncMock(
            side_effect=lambda chat_id, user_id: (
                ChatMemberOwner(user=owner, is_anonymous=False) if user_id == 10 else ChatMemberMember(user=violator)
            )
        )
        s = bot.CHAT_SETTINGS[self.chat_a]
        s["check_bio_links"] = True
        s["check_connected_channel"] = True
        s["bio_links_punishment"] = "delete"
        s["connected_channel_punishment"] = "delete"

        # 1. Configure custom Bio Link Msg & toggle Auto Delete OFF via DM callbacks + custom text
        await bot.handle_settings_callback(_make_callback(self.chat_a, 10, f"dm:cust:profmsg_bio:{self.chat_a}"), self.fake_bot)
        pm_bio = MagicMock(chat=SimpleNamespace(id=10, type=ChatType.PRIVATE), from_user=owner, text="Hi {mention} ({username})! Remove bio link in {chat_title}.")
        await bot.handle_dm_custom_text(pm_bio, self.fake_bot)
        self.assertEqual(s["bio_links_msg"], "Hi {mention} ({username})! Remove bio link in {chat_title}.")

        # Toggle Auto-Delete Bot Msg -> OFF (Not Delete)
        q_off = _make_callback(self.chat_a, 10, f"dm:pmtog:autodel:{self.chat_a}")
        await bot.handle_settings_callback(q_off, self.fake_bot)
        self.assertFalse(s["profile_msg_autodel"])
        self.assertIn("Not Delete", q_off.message.edit_text.await_args.args[0])
        pm_kb_off = q_off.message.edit_text.await_args.kwargs["reply_markup"]
        self.assertTrue(any("OFF (Not Delete)" in b.text for r in pm_kb_off.inline_keyboard for b in r))

        # Violating Bio Links sends formatted group message and does NOT auto-delete it
        self.fake_bot.send_message = AsyncMock(return_value=SimpleNamespace(delete=AsyncMock()))
        self.fake_bot.delete_message.reset_mock()
        with patch.object(
            bot.PROFILE_INSPECTOR,
            "get_profile",
            new=AsyncMock(return_value=ProfileSnapshot(user_id=6100, bio_available=True, bio_text="https://promo.io", channel_available=False)),
        ), patch.object(bot, "_delayed_delete", new=AsyncMock()) as spy_del:
            await bot.verify_member_profile_on_message(_make_group_message(self.chat_a, violator, message_id=901), self.fake_bot)
            self.fake_bot.delete_message.assert_awaited_once()
            sent_text = self.fake_bot.send_message.await_args.kwargs["text"]
            self.assertIn("@promouser", sent_text)
            self.assertIn("Test Group", sent_text)
            self.assertIn("tg://user?id=6100", sent_text)
            spy_del.assert_not_called()

        # Toggle Auto-Delete Bot Msg -> ON & disable Bio Link Msg -> sends nothing when Bio Link violates
        await bot.handle_settings_callback(_make_callback(self.chat_a, 10, f"dm:pmtog:autodel:{self.chat_a}"), self.fake_bot)
        await bot.handle_settings_callback(_make_callback(self.chat_a, 10, f"dm:pmtog:bio:{self.chat_a}"), self.fake_bot)
        self.assertTrue(s["profile_msg_autodel"])
        self.assertFalse(s["bio_links_msg_enabled"])

        self.fake_bot.send_message.reset_mock()
        with patch.object(
            bot.PROFILE_INSPECTOR,
            "get_profile",
            new=AsyncMock(return_value=ProfileSnapshot(user_id=6100, bio_available=True, bio_text="https://promo.io", channel_available=False)),
        ):
            await bot.verify_member_profile_on_message(_make_group_message(self.chat_a, violator, message_id=902), self.fake_bot)
            self.fake_bot.send_message.assert_not_awaited()

        # Set custom auto-delete delay (seconds) & reject invalid time
        await bot.handle_settings_callback(_make_callback(self.chat_a, 10, f"dm:cust:profmsg_time:{self.chat_a}"), self.fake_bot)
        pm_bad = MagicMock(chat=SimpleNamespace(id=10, type=ChatType.PRIVATE), from_user=owner, text="abc")
        await bot.handle_dm_custom_text(pm_bad, self.fake_bot)
        self.assertIn(10, bot.PENDING_CUSTOM_INPUT)
        pm_sec = MagicMock(chat=SimpleNamespace(id=10, type=ChatType.PRIVATE), from_user=owner, text="12s")
        await bot.handle_dm_custom_text(pm_sec, self.fake_bot)
        self.assertEqual(s["profile_msg_autodel_seconds"], 12)
        self.assertTrue(s["profile_msg_autodel"])

        # Connected Channel Msg ON + Auto-Delete ON (12s) -> sends Channel Msg and schedules _delayed_delete(..., 12)
        await bot.handle_settings_callback(_make_callback(self.chat_a, 10, f"dm:cust:profmsg_chan:{self.chat_a}"), self.fake_bot)
        pm_ch = MagicMock(chat=SimpleNamespace(id=10, type=ChatType.PRIVATE), from_user=owner, text="Channel link removed for {username} [{id}]")
        await bot.handle_dm_custom_text(pm_ch, self.fake_bot)
        self.fake_bot.send_message.reset_mock()
        with patch.object(
            bot.PROFILE_INSPECTOR,
            "get_profile",
            new=AsyncMock(return_value=ProfileSnapshot(user_id=6100, bio_available=True, bio_text="Clean", channel_available=True, personal_channel_id=777999)),
        ), patch.object(bot, "_delayed_delete", new=AsyncMock()) as spy_del2:
            await bot.verify_member_profile_on_message(_make_group_message(self.chat_a, violator, message_id=903), self.fake_bot)
            await asyncio.sleep(0)
            sent_ch_text = self.fake_bot.send_message.await_args.kwargs["text"]
            self.assertIn("Channel link removed for @promouser [6100]", sent_ch_text)
            spy_del2.assert_awaited_once()
            self.assertEqual(spy_del2.await_args.args[1], 12)


class TestProfileInspectorCachingAndResilience(unittest.IsolatedAsyncioTestCase):
    async def test_ttl_cache_dedup_floodwait_and_failure_safety(self):
        inspector = ProfileInspectionService(ttl_seconds=0.15, max_cache_entries=3, max_concurrency=2)
        calls = 0

        class SlowClient:
            is_configured = True
            is_ready = True

            async def get_full_user_profile(self, user_id, username=None, chat_id=None, message_id=None, aiogram_bot=None):
                nonlocal calls
                calls += 1
                await asyncio.sleep(0.03)
                return {
                    "user_id": user_id,
                    "bio_available": True,
                    "bio_text": "Clean profile",
                    "channel_available": True,
                    "personal_channel_id": None,
                    "personal_channel_title": None,
                    "personal_channel_username": None,
                }

        client = SlowClient()
        bot_api = MagicMock()
        bot_api.get_chat = AsyncMock(return_value=SimpleNamespace(bio=None, personal_chat=None))

        # 5 concurrent calls for same user -> deduplicated to 1 upstream call
        snaps = await asyncio.gather(*[
            inspector.get_profile(5001, client, bot_api, need_channel=True) for _ in range(5)
        ])
        self.assertEqual(calls, 1)
        self.assertEqual(snaps[0].bio_text, "Clean profile")

        # Subsequent call within TTL -> cached (calls stays 1)
        snap_cached = await inspector.get_profile(5001, client, bot_api, need_channel=True)
        self.assertIs(snap_cached, snaps[0])
        self.assertEqual(calls, 1)

        # Simulate elapsed TTL -> refetches
        inspector._cache[5001].fetched_at -= 10.0
        await inspector.get_profile(5001, client, bot_api, need_channel=True)
        self.assertEqual(calls, 2)

        # Bounded cache eviction (minimum bounded max_entries = 50)
        for uid in range(5100, 5155):
            inspector._cache[uid] = ProfileSnapshot(user_id=uid, bio_available=True, fetched_at=time.monotonic() + uid * 0.001)
        inspector.prune_expired()
        self.assertLessEqual(inspector.cache_size(), 50)

    async def test_floodwait_and_unavailable_profile_never_punish(self):
        class FailingClient:
            is_configured = True
            is_ready = True
            calls = 0

            async def get_full_user_profile(self, *args, **kwargs):
                self.calls += 1
                raise tl_errors.FloodWaitError(request=None, capture=20)

        inspector = ProfileInspectionService(ttl_seconds=60.0)
        client = FailingClient()
        bot_api = MagicMock()
        bot_api.get_chat = AsyncMock(side_effect=RuntimeError("Profile inaccessible"))

        snap = await inspector.get_profile(6001, client, bot_api, need_channel=True)
        self.assertFalse(snap.bio_available)
        self.assertFalse(snap.channel_available)
        self.assertEqual(client.calls, 1)

        # Second call during FloodWait cooldown does not hammer MTProto
        snap2 = await inspector.get_profile(6002, client, bot_api, need_channel=True)
        self.assertEqual(client.calls, 1)
        self.assertFalse(snap2.bio_available)

        # Ensure bot never punishes unavailable profiles
        chat_id = -100777888999
        _reset_bot_state([chat_id])
        bot.CHAT_SETTINGS[chat_id]["check_bio_links"] = True
        bot.CHAT_SETTINGS[chat_id]["check_connected_channel"] = True
        user = _make_user(6001, "UnknownProfile")
        with patch.object(
            bot.PROFILE_INSPECTOR,
            "get_profile",
            new=AsyncMock(return_value=ProfileSnapshot(user_id=6001, bio_available=False, channel_available=False)),
        ):
            res = await bot.verify_member_profile_on_message(_make_group_message(chat_id, user, message_id=90), bot_api)
            self.assertFalse(res)


class TestDatabasePersistenceModels(unittest.IsolatedAsyncioTestCase):
    def test_models_roundtrip_and_backward_compatibility(self):
        old_doc = {
            "chat_id": -100123456,
            "chat_title": "Legacy Chat",
            "bio_links_check": False,
        }
        model = ChatSettingsModel.model_validate(old_doc)
        self.assertFalse(model.check_connected_channel)
        self.assertEqual(model.bio_links_punishment, "delete_warn")
        self.assertEqual(model.bio_links_punishment_duration, 86400)
        self.assertTrue(model.allow_admin_bio_links)

        mem = model.to_in_memory_dict()
        mem["check_bio_links"] = False
        mem["check_connected_channel"] = True
        mem["bio_links_punishment"] = "delete_ban"
        mem["bio_links_punishment_duration"] = 7200
        mem["bio_links_msg_enabled"] = False
        mem["bio_links_msg"] = "Custom {mention}"
        mem["connected_channel_msg_enabled"] = False
        mem["connected_channel_msg"] = "Chan {username}"
        mem["profile_msg_autodel"] = False
        mem["profile_msg_autodel_seconds"] = 18
        model2 = ChatSettingsModel.from_in_memory_dict(-100123456, "Legacy Chat", mem)
        self.assertFalse(model2.check_bio_links)
        self.assertTrue(model2.check_connected_channel)
        self.assertEqual(model2.bio_links_punishment, "delete_ban")
        self.assertEqual(model2.bio_links_punishment_duration, 7200)
        self.assertFalse(model2.bio_links_msg_enabled)
        self.assertEqual(model2.bio_links_msg, "Custom {mention}")
        self.assertFalse(model2.connected_channel_msg_enabled)
        self.assertEqual(model2.connected_channel_msg, "Chan {username}")
        self.assertFalse(model2.profile_msg_autodel)
        self.assertEqual(model2.profile_msg_autodel_seconds, 18)

        ex_model = ProfileExemptionModel(chat_id=-1001, user_id=22, exempt_bio_links=True, exempt_connected_channel=False, granted_by=10)
        self.assertTrue(ex_model.exempt_bio_links)
        auth_model = AuthorizedAdminModel(chat_id=-1001, user_id=33, can_delegate=True, granted_by=10)
        self.assertTrue(auth_model.can_delegate)

    async def test_hydration_from_mocked_mongodb(self):
        fake_db = MagicMock()

        async def _iter(docs):
            for d in docs:
                yield d

        fake_db.profile_exemptions.find.return_value = _iter([
            {"chat_id": -10055, "user_id": 77, "exempt_bio_links": True, "exempt_connected_channel": True}
        ])
        fake_db.authorized_admins.find.return_value = _iter([
            {"chat_id": -10055, "user_id": 88, "can_delegate": False, "granted_by": 10}
        ])

        ex_cache = {}
        auth_cache = {}
        with patch("database.service.MongoDBManager.is_connected", return_value=True), \
             patch("database.service.MongoDBManager.get_database", return_value=fake_db):
            await DatabaseService.hydrate_profile_exemptions(ex_cache)
            await DatabaseService.hydrate_authorized_admins(auth_cache)

        self.assertTrue(ex_cache[-10055][77]["exempt_bio_links"])
        self.assertIn(88, auth_cache[-10055])


if __name__ == "__main__":
    unittest.main()
