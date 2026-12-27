import asyncio
import copy
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError

import bot
from database.models import ChatSettingsModel
from profile_checks import ProfileSnapshot
from media_block import (
    ALL_CATEGORIES,
    CATEGORY_MAP,
    PAGE_CATEGORIES,
    AlbumModerationCoordinator,
    classify_message_categories,
    compute_telegram_until_date,
    evaluate_and_enforce_media_block,
    format_media_block_text,
    generate_media_block_keyboard,
    get_category_rule,
    get_normalized_media_rules,
    handle_media_block_callback,
    has_any_active_media_rule,
    inspect_uppercase,
    is_single_unicode_emoji,
    migrate_legacy_media_settings,
    resolve_overlapping_rules,
    set_category_punishment,
    toggle_category_delete,
)


def make_msg(chat_id=-100999888777, user_id=4001, msg_id=101, **kwargs):
    msg = MagicMock()
    msg.chat = SimpleNamespace(id=chat_id, title="Media Audit Group", type=ChatType.SUPERGROUP)
    msg.from_user = SimpleNamespace(
        id=user_id,
        first_name="Member",
        full_name="Member User",
        username="memberuser",
        is_bot=kwargs.pop("is_bot", False),
    )
    msg.message_id = msg_id
    msg.sender_chat = None
    msg.text = None
    msg.caption = None
    msg.entities = []
    msg.caption_entities = []
    msg.media_group_id = None
    msg.reply_markup = None
    msg.forward_origin = None
    msg.forward_from = None
    msg.forward_from_chat = None
    msg.forward_sender_name = None
    msg.forward_date = None
    msg.is_automatic_forward = False
    msg.quote = None
    # Media & special attributes default to None/False
    for attr in (
        "story",
        "reply_to_story",
        "web_app_data",
        "connected_website",
        "guest_bot_caller_user",
        "guest_bot_caller_chat",
        "guest_query_id",
        "via_bot",
        "giveaway",
        "giveaway_winners",
        "giveaway_created",
        "giveaway_completed",
        "contact",
        "location",
        "venue",
        "invoice",
        "successful_payment",
        "refunded_payment",
        "paid_media",
        "is_paid_post",
        "paid_message_price_changed",
        "paid_star_count",
        "rich_message",
        "live_photo",
        "photo",
        "video",
        "animation",
        "sticker",
        "document",
        "voice",
        "audio",
        "video_note",
        "dice",
        "poll",
        "checklist",
        "game",
    ):
        setattr(msg, attr, None)
    msg.has_media_spoiler = False
    for k, v in kwargs.items():
        setattr(msg, k, v)
    msg.delete = AsyncMock()
    msg.reply = AsyncMock()
    return msg


def make_fake_bot(bot_id=777111):
    fb = MagicMock()
    fb.id = bot_id
    fb.send_message = AsyncMock()
    fb.ban_chat_member = AsyncMock()
    fb.unban_chat_member = AsyncMock()
    fb.restrict_chat_member = AsyncMock()
    fb.delete_message = AsyncMock()
    fb.edit_message_text = AsyncMock()
    return fb


class MediaBlockSystemTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.chat_a = -1001112223331
        self.chat_b = -1001112223332
        bot.CHAT_SETTINGS.pop(self.chat_a, None)
        bot.CHAT_SETTINGS.pop(self.chat_b, None)
        bot.CHAT_TITLES[self.chat_a] = "Group Alpha"
        bot.CHAT_TITLES[self.chat_b] = "Group Beta"
        bot.MEDIA_COORDINATOR.clear()
        bot.WARN_CACHE.pop(self.chat_a, None)
        bot.WARN_TIMESTAMPS.pop(self.chat_a, None)
        bot.PROFILE_EXEMPTIONS_CACHE.pop(self.chat_a, None)

    def test_catalog_pages_and_29_categories(self):
        self.assertEqual(len(ALL_CATEGORIES), 29)
        self.assertEqual(len(PAGE_CATEGORIES[1]), 9)
        self.assertEqual(len(PAGE_CATEGORIES[2]), 10)
        self.assertEqual(len(PAGE_CATEGORIES[3]), 10)
        for key, spec in CATEGORY_MAP.items():
            self.assertTrue(spec.api_supported)
            self.assertTrue(spec.delete_supported)

    def test_all_29_categories_positive_and_negative_detection(self):
        # Plain text triggers zero categories
        self.assertEqual(classify_message_categories(make_msg(text="Hello team, see you at 5pm!")), [])

        cases = [
            ("story", make_msg(story=SimpleNamespace(id=1)), make_msg(photo=[SimpleNamespace(file_unique_id="p")])),
            ("story", make_msg(forward_origin=SimpleNamespace(type="story")), make_msg(forward_origin=SimpleNamespace(type="chat"))),
            (
                "widget",
                make_msg(
                    text="Login",
                    reply_markup=SimpleNamespace(
                        inline_keyboard=[[SimpleNamespace(text="App", web_app=SimpleNamespace(url="https://x.io"), login_url=None)]]
                    ),
                ),
                make_msg(
                    text="Normal button",
                    reply_markup=SimpleNamespace(
                        inline_keyboard=[[SimpleNamespace(text="Docs", url="https://t.me", callback_data=None, web_app=None, login_url=None)]]
                    ),
                ),
            ),
            ("guest_bot", make_msg(guest_bot_caller_user=SimpleNamespace(id=55)), make_msg(via_bot=SimpleNamespace(id=66))),
            ("inline_bot", make_msg(via_bot=SimpleNamespace(id=66, is_bot=True)), make_msg(is_bot=True)),
            ("giveaway", make_msg(giveaway=SimpleNamespace(prize_description="Premium")), make_msg(text="Free giveaway text")),
            ("contacts", make_msg(contact=SimpleNamespace(phone_number="+15550001")), make_msg(text="Call +1 555 0001")),
            ("location", make_msg(location=SimpleNamespace(latitude=12.3, longitude=45.6, live_period=300)), make_msg(text="Delhi India")),
            ("payments", make_msg(invoice=SimpleNamespace(title="Order", total_amount=100)), make_msg(text="Price is $10")),
            ("payments", make_msg(paid_star_count=50), make_msg(text="50 stars in text")),
            (
                "rich_msg",
                make_msg(rich_message=SimpleNamespace(blocks=[])),
                make_msg(text="Bold link", entities=[SimpleNamespace(type="bold"), SimpleNamespace(type="url")]),
            ),
            ("photo", make_msg(photo=[SimpleNamespace(file_unique_id="p1")]), make_msg(document=SimpleNamespace(file_unique_id="d1"))),
            ("video", make_msg(video=SimpleNamespace(file_unique_id="v1")), make_msg(animation=SimpleNamespace(file_unique_id="g1"))),
            (
                "album",
                make_msg(media_group_id="grp_999", photo=[SimpleNamespace(file_unique_id="p1")]),
                make_msg(media_group_id=None, photo=[SimpleNamespace(file_unique_id="p1")]),
            ),
            ("live_photo", make_msg(live_photo=SimpleNamespace(id=1)), make_msg(photo=[SimpleNamespace(file_unique_id="p1")])),
            ("gif", make_msg(animation=SimpleNamespace(file_unique_id="g1")), make_msg(video=SimpleNamespace(file_unique_id="v1"))),
            (
                "sticker",
                make_msg(sticker=SimpleNamespace(is_animated=False, is_video=False)),
                make_msg(sticker=SimpleNamespace(is_animated=True, is_video=False)),
            ),
            (
                "anim_stickers",
                make_msg(sticker=SimpleNamespace(is_animated=False, is_video=True)),
                make_msg(sticker=SimpleNamespace(is_animated=False, is_video=False)),
            ),
            ("file", make_msg(document=SimpleNamespace(file_unique_id="d1")), make_msg(animation=SimpleNamespace(file_unique_id="g1"), document=SimpleNamespace(file_unique_id="d1"))),
            ("voice", make_msg(voice=SimpleNamespace(file_unique_id="vo1")), make_msg(audio=SimpleNamespace(file_unique_id="au1"))),
            ("audio", make_msg(audio=SimpleNamespace(file_unique_id="au1")), make_msg(voice=SimpleNamespace(file_unique_id="vo1"))),
            ("round_video", make_msg(video_note=SimpleNamespace(file_unique_id="vn1")), make_msg(video=SimpleNamespace(file_unique_id="v1"))),
            ("anim_games", make_msg(dice=SimpleNamespace(emoji="🎲", value=6)), make_msg(game=SimpleNamespace(title="Chess"))),
            ("anim_emoji", make_msg(text="😂"), make_msg(text="😂😂")),
            ("anim_emoji", make_msg(text="❤️‍🔥"), make_msg(text="😂 hello")),
            ("prem_emoji", make_msg(caption="Look", caption_entities=[SimpleNamespace(type="custom_emoji")]), make_msg(text="😀🔥👍")),
            ("polls", make_msg(poll=SimpleNamespace(question="Vote?")), make_msg(text="Poll option A or B")),
            ("checklist", make_msg(checklist=SimpleNamespace(title="Tasks")), make_msg(text="- [ ] task 1")),
            ("uppercase", make_msg(text="HELLO EVERYONE READ THIS ANNOUNCEMENT RIGHT NOW"), make_msg(text="OK USA AI 123456 🔥")),
            ("uppercase", make_msg(caption="ПРИВЕТ ВСЕМ СРОЧНАЯ НОВОСТЬ СЕГОДНЯ"), make_msg(text="This is a normal mixed case message.")),
            ("games", make_msg(game=SimpleNamespace(title="Tetris")), make_msg(dice=SimpleNamespace(emoji="🏀", value=3))),
            ("spoiler", make_msg(caption="secret", caption_entities=[SimpleNamespace(type="spoiler")]), make_msg(text="secret", entities=[SimpleNamespace(type="italic")])),
            ("spoiler_media", make_msg(photo=[SimpleNamespace(file_unique_id="sp1")], has_media_spoiler=True), make_msg(photo=[SimpleNamespace(file_unique_id="sp2")], has_media_spoiler=False)),
        ]
        for expected_key, pos_msg, neg_msg in cases:
            with self.subTest(category=expected_key):
                self.assertIn(expected_key, classify_message_categories(pos_msg))
                self.assertNotIn(expected_key, classify_message_categories(neg_msg))

        # Album item does NOT duplicate standalone photo/video tag
        album_photo_cats = classify_message_categories(
            make_msg(media_group_id="ag1", photo=[SimpleNamespace(file_unique_id="p1")])
        )
        self.assertEqual(album_photo_cats, ["album"])

        # Spoiler photo still also classifies photo so either rule can catch it
        sp_photo_cats = classify_message_categories(
            make_msg(photo=[SimpleNamespace(file_unique_id="p1")], has_media_spoiler=True)
        )
        self.assertIn("spoiler_media", sp_photo_cats)
        self.assertIn("photo", sp_photo_cats)

        # Single Unicode Emoji positives & strict negative guards
        for single in ("😂", "❤️", "🔥", "👍🏻", "👨‍👩‍👧‍👦", "❤️‍🔥", "🇮🇳", "1️⃣", "🏴󠁧󠁢󠁥󠁮󠁧󠁿", " 😂 "):
            with self.subTest(single_emoji=single):
                self.assertTrue(is_single_unicode_emoji(single))
                self.assertEqual(classify_message_categories(make_msg(text=single)), ["anim_emoji"])
        for non_single in (
            "😂😂", "😂 👍", "😂 hi", "hi 😂", "😂!", "1", "123", "A", "?", "!", "©", "✓", "", "   ",
        ):
            with self.subTest(non_single=non_single):
                self.assertFalse(is_single_unicode_emoji(non_single))
                self.assertNotIn("anim_emoji", classify_message_categories(make_msg(text=non_single)))
        # Photo with single-emoji caption or custom_emoji entity must NOT trigger anim_emoji
        self.assertNotIn(
            "anim_emoji",
            classify_message_categories(make_msg(photo=[SimpleNamespace(file_unique_id="p1")], caption="😂")),
        )
        self.assertNotIn(
            "anim_emoji",
            classify_message_categories(make_msg(text="😂", entities=[SimpleNamespace(type="custom_emoji")])),
        )

        # Uppercase custom threshold inspection
        self.assertFalse(inspect_uppercase("READ THIS NOW", min_letters=12, min_percent=80))
        self.assertTrue(inspect_uppercase("READ THIS MESSAGE RIGHT NOW!", min_letters=12, min_percent=80))

    async def test_punishment_and_delete_matrix_plus_short_duration_floor(self):
        fake_bot = make_fake_bot()
        coord = AlbumModerationCoordinator()
        metrics = {"violations_handled": 0}
        audit_mock = MagicMock()
        warn_mock = AsyncMock()

        matrix = [
            ("off", False, False, None),
            ("off", True, True, None),
            ("warn", False, False, "warn"),
            ("warn", True, True, "warn"),
            ("kick", False, False, "kick"),
            ("kick", True, True, "kick"),
            ("mute", False, False, "mute"),
            ("mute", True, True, "mute"),
            ("ban", False, False, "ban"),
            ("ban", True, True, "ban"),
        ]

        for idx, (pun, del_on, exp_del, exp_pun) in enumerate(matrix, start=1):
            with self.subTest(punishment=pun, delete=del_on):
                fake_bot.reset_mock()
                audit_mock.reset_mock()
                warn_mock.reset_mock()
                settings = {
                    "media_rules": {"sticker": {"punishment": pun, "delete": del_on}},
                    "media_mute_duration": 30,  # short timed mute must NOT pass <30s until_date
                    "media_ban_duration": 0,    # permanent ban passes None
                }
                for key in CATEGORY_MAP:
                    if key != "sticker":
                        settings["media_rules"][key] = {"punishment": "off", "delete": False}

                msg = make_msg(
                    chat_id=self.chat_a,
                    msg_id=500 + idx,
                    sticker=SimpleNamespace(is_animated=False, is_video=False),
                )
                acted = await evaluate_and_enforce_media_block(
                    message=msg,
                    bot=fake_bot,
                    settings=settings,
                    is_admin=False,
                    is_exempt_media=False,
                    coordinator=coord,
                    warn_fn=warn_mock,
                    audit_fn=audit_mock,
                    metrics_dict=metrics,
                    format_duration_fn=bot.format_duration,
                )
                expected_acted = exp_del or (exp_pun is not None)
                self.assertEqual(acted, expected_acted)
                if exp_del:
                    msg.delete.assert_awaited_once()
                else:
                    msg.delete.assert_not_awaited()

                if exp_pun == "warn":
                    warn_mock.assert_awaited_once()
                elif exp_pun == "kick":
                    fake_bot.ban_chat_member.assert_awaited_once()
                    fake_bot.unban_chat_member.assert_awaited_once()
                elif exp_pun == "mute":
                    fake_bot.restrict_chat_member.assert_awaited_once()
                    until_val = fake_bot.restrict_chat_member.call_args.kwargs["until_date"]
                    self.assertGreaterEqual(until_val - int(time.time()), 30)
                elif exp_pun == "ban":
                    fake_bot.ban_chat_member.assert_awaited_once()
                    self.assertIsNone(fake_bot.ban_chat_member.call_args.kwargs["until_date"])

        # Short duration safety helper checks
        self.assertIsNone(compute_telegram_until_date(0, now_ts=1000.0))
        self.assertEqual(compute_telegram_until_date(10, now_ts=1000.0), 1035)
        self.assertEqual(compute_telegram_until_date(99999999, now_ts=1000.0), 1000 + 31536000)

    async def test_overlapping_rules_resolve_strongest_and_album_single_punishment(self):
        fake_bot = make_fake_bot()
        coord = AlbumModerationCoordinator()
        metrics = {"violations_handled": 0}
        audit_mock = MagicMock()
        warn_mock = AsyncMock()

        settings = {"media_rules": {}}
        for key in CATEGORY_MAP:
            settings["media_rules"][key] = {"punishment": "off", "delete": False}
        settings["media_rules"]["photo"] = {"punishment": "warn", "delete": False}
        settings["media_rules"]["spoiler_media"] = {"punishment": "ban", "delete": True}
        settings["media_ban_duration"] = 3600

        # Message triggers both Photo (warn, delete=False) and Spoiler Media (ban, delete=True)
        msg = make_msg(chat_id=self.chat_a, msg_id=801, photo=[SimpleNamespace(file_unique_id="sp")], has_media_spoiler=True)
        await evaluate_and_enforce_media_block(
            msg, fake_bot, settings, False, False, coord, warn_mock, audit_mock, metrics, bot.format_duration
        )
        msg.delete.assert_awaited_once()
        warn_mock.assert_not_awaited()
        fake_bot.ban_chat_member.assert_awaited_once()

        # Album with 5 items: deletes every item, warns ONCE
        fake_bot.reset_mock()
        warn_mock.reset_mock()
        settings["media_rules"]["album"] = {"punishment": "warn", "delete": True}
        album_msgs = [
            make_msg(chat_id=self.chat_a, msg_id=900 + i, media_group_id="alb_42", photo=[SimpleNamespace(file_unique_id=f"p{i}")])
            for i in range(5)
        ]
        await asyncio.gather(*(
            evaluate_and_enforce_media_block(
                m, fake_bot, settings, False, False, coord, warn_mock, audit_mock, metrics, bot.format_duration
            )
            for m in album_msgs
        ))
        for m in album_msgs:
            m.delete.assert_awaited_once()
        warn_mock.assert_awaited_once()

    async def test_edits_live_location_dedup_exemptions_and_delete_failure_resilience(self):
        fake_bot = make_fake_bot()
        coord = AlbumModerationCoordinator()
        metrics = {"violations_handled": 0}
        audit_mock = MagicMock()
        warn_mock = AsyncMock()

        settings = {"media_rules": {k: {"punishment": "off", "delete": False} for k in CATEGORY_MAP}}
        settings["media_rules"]["location"] = {"punishment": "warn", "delete": True}
        settings["media_rules"]["uppercase"] = {"punishment": "warn", "delete": True}

        # Live location initial post -> moderated once
        loc_msg = make_msg(chat_id=self.chat_a, msg_id=1001, location=SimpleNamespace(latitude=1.0, longitude=2.0, live_period=600))
        await evaluate_and_enforce_media_block(
            loc_msg, fake_bot, settings, False, False, coord, warn_mock, audit_mock, metrics, bot.format_duration, is_edited=False
        )
        warn_mock.assert_awaited_once()

        # Live location edited coordinate update (same or different message_id) -> skipped cleanly
        loc_edit = make_msg(chat_id=self.chat_a, msg_id=1001, location=SimpleNamespace(latitude=1.1, longitude=2.1, live_period=580))
        acted_edit = await evaluate_and_enforce_media_block(
            loc_edit, fake_bot, settings, False, False, coord, warn_mock, audit_mock, metrics, bot.format_duration, is_edited=True
        )
        self.assertFalse(acted_edit)
        warn_mock.assert_awaited_once()

        # Edited text message becoming UPPERCASE -> caught & warned even if delete raises BadRequest
        edit_caps = make_msg(chat_id=self.chat_a, msg_id=1002, text="THIS EDITED TEXT BECAME SHOUTING SPAM")
        edit_caps.delete = AsyncMock(side_effect=TelegramBadRequest(method=MagicMock(), message="can't delete"))
        acted_caps = await evaluate_and_enforce_media_block(
            edit_caps, fake_bot, settings, False, False, coord, warn_mock, audit_mock, metrics, bot.format_duration, is_edited=True
        )
        self.assertTrue(acted_caps)
        self.assertEqual(warn_mock.await_count, 2)

        # Bot self-exclusion and Admin exemption
        self_msg = make_msg(chat_id=self.chat_a, user_id=777111, msg_id=1003, text="THIS IS MY BOT MESSAGE IN CAPS")
        self.assertFalse(await evaluate_and_enforce_media_block(
            self_msg, fake_bot, settings, False, False, coord, warn_mock, audit_mock, metrics, bot.format_duration
        ))
        admin_msg = make_msg(chat_id=self.chat_a, user_id=2001, msg_id=1004, text="ADMIN ALL CAPS ANNOUNCEMENT")
        self.assertFalse(await evaluate_and_enforce_media_block(
            admin_msg, fake_bot, settings, True, False, coord, warn_mock, audit_mock, metrics, bot.format_duration
        ))
        exempt_msg = make_msg(chat_id=self.chat_a, user_id=2002, msg_id=1005, text="EXEMPT USER MESSAGE IN ALL CAPS")
        self.assertFalse(await evaluate_and_enforce_media_block(
            exempt_msg, fake_bot, settings, False, True, coord, warn_mock, audit_mock, metrics, bot.format_duration
        ))

    async def test_ui_layouts_styles_fallback_db_rollback_and_auth(self):
        s = copy.deepcopy(bot.DEFAULT_CHAT_CONFIG)
        s["block_photo"] = True
        s["media_action"] = "warn"
        migrate_legacy_media_settings(s)

        # Unconfigured categories remain off + delete False
        self.assertEqual(get_category_rule(s, "photo"), {"punishment": "warn", "delete": True})
        self.assertEqual(get_category_rule(s, "story"), {"punishment": "off", "delete": False})
        self.assertEqual(get_category_rule(s, "rich_msg"), {"punishment": "off", "delete": False})

        for page, expected_rows in ((1, 9), (2, 10), (3, 10)):
            txt = format_media_block_text("My Group", s, page=page)
            self.assertIn(f"Page {page}/3", txt)
            kb = generate_media_block_keyboard(self.chat_a, s, page=page, is_dm=True)
            # expected_rows category rows + 1 page row + 1 target scope row + 1 bottom row
            self.assertEqual(len(kb.inline_keyboard), expected_rows + 3)
            self.assertEqual(len(kb.inline_keyboard[expected_rows + 1]), 3)
            for row in kb.inline_keyboard[:expected_rows]:
                self.assertEqual(len(row), 7)
                for btn in row:
                    self.assertLessEqual(len(btn.callback_data.encode("utf-8")), 64)
            # Fallback mode strips inline style safely
            kb_fb = generate_media_block_keyboard(self.chat_a, s, page=page, is_dm=True, force_default_style=True)
            for btn in kb_fb.inline_keyboard[0]:
                self.assertIsNone(getattr(btn, "style", None))

        # Info button alerts explanation & limitations
        fake_bot = make_fake_bot()
        q_info = MagicMock()
        q_info.from_user = SimpleNamespace(id=1001)
        q_info.message = MagicMock()
        q_info.answer = AsyncMock()
        await handle_media_block_callback(
            q_info, fake_bot, self.chat_a, ["dm", "mb", "info", str(self.chat_a), "3", "anim_emoji"],
            s, "My Group", True, AsyncMock(return_value=True), {}, AsyncMock()
        )
        q_info.answer.assert_awaited_once()
        self.assertIn("Animated Emoji", q_info.answer.call_args.args[0])

        # Failed DB persistence rolls back in-memory state cleanly
        q_fail = MagicMock()
        q_fail.from_user = SimpleNamespace(id=1001)
        q_fail.message = MagicMock()
        q_fail.message.edit_text = AsyncMock()
        q_fail.answer = AsyncMock()
        await handle_media_block_callback(
            q_fail, fake_bot, self.chat_a, ["dm", "mb", "pun", str(self.chat_a), "1", "story", "ban"],
            s, "My Group", True, AsyncMock(return_value=False), {}, AsyncMock()
        )
        self.assertEqual(get_category_rule(s, "story"), {"punishment": "off", "delete": False})
        q_fail.message.edit_text.assert_not_awaited()
        self.assertIn("Failed to save", q_fail.answer.call_args.args[0])

        # Successful persistence updates rule & edits message cleanly (including style-error retry fallback)
        q_ok = MagicMock()
        q_ok.from_user = SimpleNamespace(id=1001)
        q_ok.message = MagicMock()
        q_ok.message.edit_text = AsyncMock(
            side_effect=[TelegramBadRequest(method=MagicMock(), message="BUTTON_STYLE_INVALID"), None]
        )
        q_ok.answer = AsyncMock()
        await handle_media_block_callback(
            q_ok, fake_bot, self.chat_a, ["dm", "mb", "del", str(self.chat_a), "1", "story"],
            s, "My Group", True, AsyncMock(return_value=True), {}, AsyncMock()
        )
        self.assertEqual(get_category_rule(s, "story"), {"punishment": "off", "delete": True})
        self.assertEqual(q_ok.message.edit_text.await_count, 2)

        # Pydantic round-trip preserves media_rules & durations cleanly
        model = ChatSettingsModel.from_in_memory_dict(self.chat_a, "My Group", s)
        restored = model.to_in_memory_dict()
        self.assertTrue(restored["media_rules"]["story"]["delete"])
        self.assertEqual(restored["media_rules"]["photo"]["punishment"], "warn")

        # Unauthorized member callback blocked at handle_settings_callback level
        q_unauth = MagicMock()
        q_unauth.data = f"dm:mb:pun:{self.chat_a}:1:story:ban"
        q_unauth.from_user = SimpleNamespace(id=99999)
        q_unauth.message = SimpleNamespace(chat=SimpleNamespace(type=ChatType.PRIVATE, id=99999), sender_chat=None)
        q_unauth.answer = AsyncMock()
        with patch.object(bot, "check_can_setup_bot", new=AsyncMock(return_value=False)), \
             patch.object(bot, "check_can_manage_promote_powers", new=AsyncMock(return_value=False)):
            await bot.handle_settings_callback(q_unauth, fake_bot)
        q_unauth.answer.assert_awaited_once()
        self.assertIn("Only", q_unauth.answer.call_args.args[0])

    async def test_group_interceptor_and_edited_message_integration(self):
        fake_bot = make_fake_bot()
        bot.CHAT_SETTINGS[self.chat_a] = copy.deepcopy(bot.DEFAULT_CHAT_CONFIG)
        bot.CHAT_SETTINGS[self.chat_b] = copy.deepcopy(bot.DEFAULT_CHAT_CONFIG)
        set_category_punishment(bot.CHAT_SETTINGS[self.chat_a], "contacts", "warn")
        toggle_category_delete(bot.CHAT_SETTINGS[self.chat_a], "contacts")
        set_category_punishment(bot.CHAT_SETTINGS[self.chat_a], "uppercase", "mute")

        target_user = SimpleNamespace(id=5005, first_name="Spammer", full_name="Spammer", username="spammer", is_bot=False)
        contact_msg = make_msg(chat_id=self.chat_a, user_id=5005, msg_id=2001, contact=SimpleNamespace(phone_number="+12345"))
        contact_msg.from_user = target_user

        with patch.object(bot, "check_admin_rights", new=AsyncMock(return_value=False)), \
             patch.object(bot.PROFILE_INSPECTOR, "get_profile", new=AsyncMock(return_value=ProfileSnapshot(user_id=5005, bio_available=False, channel_available=False))):
            await bot.message_media_and_link_interceptor(contact_msg, fake_bot)
        contact_msg.delete.assert_awaited_once()
        self.assertEqual(bot.WARN_CACHE[self.chat_a][5005], 1)

        # Group B has Contacts OFF -> allowed!
        contact_b = make_msg(chat_id=self.chat_b, user_id=5005, msg_id=2002, contact=SimpleNamespace(phone_number="+12345"))
        contact_b.from_user = target_user
        with patch.object(bot, "check_admin_rights", new=AsyncMock(return_value=False)), \
             patch.object(bot.PROFILE_INSPECTOR, "get_profile", new=AsyncMock(return_value=ProfileSnapshot(user_id=5005, bio_available=False, channel_available=False))):
            await bot.message_media_and_link_interceptor(contact_b, fake_bot)
        contact_b.delete.assert_not_awaited()

        # Edited message turning into ALL CAPS triggers mute via edited_message handler
        edited_caps = make_msg(chat_id=self.chat_a, user_id=5006, msg_id=2003, text="BUY CRYPTO GUARANTEED PROFITS NOW!!!")
        with patch.object(bot, "check_admin_rights", new=AsyncMock(return_value=False)):
            await bot.edited_message_media_interceptor(edited_caps, fake_bot)
        fake_bot.restrict_chat_member.assert_awaited_once()

        # Standalone single emoji blocked when anim_emoji enabled; double emoji or emoji+text allowed
        set_category_punishment(bot.CHAT_SETTINGS[self.chat_a], "anim_emoji", "warn")
        toggle_category_delete(bot.CHAT_SETTINGS[self.chat_a], "anim_emoji")
        single_emo = make_msg(chat_id=self.chat_a, user_id=5007, msg_id=2004, text="😂")
        double_emo = make_msg(chat_id=self.chat_a, user_id=5007, msg_id=2005, text="😂😂")
        text_emo = make_msg(chat_id=self.chat_a, user_id=5007, msg_id=2006, text="😂 lol")
        with patch.object(bot, "check_admin_rights", new=AsyncMock(return_value=False)), \
             patch.object(bot.PROFILE_INSPECTOR, "get_profile", new=AsyncMock(return_value=ProfileSnapshot(user_id=5007, bio_available=False, channel_available=False))):
            await bot.message_media_and_link_interceptor(single_emo, fake_bot)
            await bot.message_media_and_link_interceptor(double_emo, fake_bot)
            await bot.message_media_and_link_interceptor(text_emo, fake_bot)
        single_emo.delete.assert_awaited_once()
        double_emo.delete.assert_not_awaited()
        text_emo.delete.assert_not_awaited()
        self.assertEqual(bot.WARN_CACHE[self.chat_a][5007], 1)

    async def test_message_scheduler_keyboards_not_classified_as_widgets(self):
        from message_scheduler.models import build_aiogram_keyboard

        sched_kb = build_aiogram_keyboard([
            [
                {"text": "Visit Site", "url": "https://example.org", "style": "primary"},
                {"text": "Join Channel", "url": "https://t.me/example", "style": "success"},
            ]
        ])
        msg = make_msg(text="Scheduled Announcement", reply_markup=sched_kb)
        self.assertEqual(classify_message_categories(msg), [])

    async def test_concurrent_album_async_yield_and_duplicate_delivery_no_double_punish(self):
        fake_bot = make_fake_bot()
        coord = AlbumModerationCoordinator()
        metrics = {"violations_handled": 0}
        audit_mock = MagicMock()
        warn_mock = AsyncMock()

        settings = {"media_rules": {k: {"punishment": "off", "delete": False} for k in CATEGORY_MAP}}
        settings["media_rules"]["album"] = {"punishment": "warn", "delete": True}

        async def slow_delete():
            await asyncio.sleep(0.02)

        msgs = []
        for i in range(5):
            m = make_msg(chat_id=self.chat_a, msg_id=3100 + i, media_group_id="race_grp_1", photo=[SimpleNamespace(file_unique_id=f"rp{i}")])
            m.delete = AsyncMock(side_effect=slow_delete)
            msgs.append(m)

        await asyncio.gather(*(
            evaluate_and_enforce_media_block(
                m, fake_bot, settings, False, False, coord, warn_mock, audit_mock, metrics, bot.format_duration
            )
            for m in msgs
        ))
        warn_mock.assert_awaited_once()

        # Re-delivered duplicate message_id update is ignored cleanly
        dup_again = make_msg(chat_id=self.chat_a, msg_id=3100, media_group_id="race_grp_1", photo=[SimpleNamespace(file_unique_id="rp0")])
        self.assertFalse(await evaluate_and_enforce_media_block(
            dup_again, fake_bot, settings, False, False, coord, warn_mock, audit_mock, metrics, bot.format_duration
        ))
        warn_mock.assert_awaited_once()

    async def test_concurrent_admin_updates_and_scoped_rollback_no_overwrite(self):
        s = copy.deepcopy(bot.DEFAULT_CHAT_CONFIG)
        migrate_legacy_media_settings(s)
        fake_bot = make_fake_bot()

        # Simulate Admin A starting an update on 'story' whose DB call yields and FAILS,
        # while Admin B concurrently updates 'photo' and SUCCEEDS during Admin A's await.
        admin_a_started = asyncio.Event()
        admin_b_done = asyncio.Event()

        async def persist_mock(cid, title, dot_updates, mem_dict):
            if "media_rules.story" in dot_updates:
                admin_a_started.set()
                await admin_b_done.wait()
                return False
            return True

        q_a = MagicMock()
        q_a.from_user = SimpleNamespace(id=1001)
        q_a.message = MagicMock()
        q_a.message.edit_text = AsyncMock()
        q_a.answer = AsyncMock()

        q_b = MagicMock()
        q_b.from_user = SimpleNamespace(id=1002)
        q_b.message = MagicMock()
        q_b.message.edit_text = AsyncMock()
        q_b.answer = AsyncMock()

        task_a = asyncio.create_task(
            handle_media_block_callback(
                q_a, fake_bot, self.chat_a, ["dm", "mb", "pun", str(self.chat_a), "1", "story", "ban"],
                s, "My Group", True, persist_mock, {}, AsyncMock()
            )
        )
        await admin_a_started.wait()
        await handle_media_block_callback(
            q_b, fake_bot, self.chat_a, ["dm", "mb", "pun", str(self.chat_a), "2", "photo", "mute"],
            s, "My Group", True, persist_mock, {}, AsyncMock()
        )
        admin_b_done.set()
        await task_a

        # Admin B's successful update to 'photo' MUST remain intact; only Admin A's 'story' rolled back!
        self.assertEqual(get_category_rule(s, "photo")["punishment"], "mute")
        self.assertEqual(get_category_rule(s, "story"), {"punishment": "off", "delete": False})

    async def test_overlapping_media_and_link_rules_issue_single_punishment(self):
        fake_bot = make_fake_bot()
        bot.CHAT_SETTINGS[self.chat_a] = copy.deepcopy(bot.DEFAULT_CHAT_CONFIG)
        set_category_punishment(bot.CHAT_SETTINGS[self.chat_a], "photo", "mute")
        bot.CHAT_SETTINGS[self.chat_a]["block_links"] = True
        bot.CHAT_SETTINGS[self.chat_a]["link_action"] = "warn"

        target_user = SimpleNamespace(id=6006, first_name="Overlap", full_name="Overlap", username="overlap", is_bot=False)
        msg = make_msg(
            chat_id=self.chat_a,
            user_id=6006,
            msg_id=4101,
            photo=[SimpleNamespace(file_unique_id="ovp1")],
            caption="Check https://spam.example",
            caption_entities=[SimpleNamespace(type="url", url=None)],
        )
        msg.from_user = target_user

        with patch.object(bot, "check_admin_rights", new=AsyncMock(return_value=False)):
            await bot.message_media_and_link_interceptor(msg, fake_bot)

        # Photo=Mute applied ONCE; link_action=warn MUST NOT stack a second warning!
        fake_bot.restrict_chat_member.assert_awaited_once()
        self.assertEqual(bot.WARN_CACHE[self.chat_a].get(6006, 0), 0)

    def test_new_categories_disabled_by_default_and_preserve_existing_config(self):
        fresh = copy.deepcopy(bot.DEFAULT_CHAT_CONFIG)
        self.assertFalse(has_any_active_media_rule(fresh))
        rules = get_normalized_media_rules(fresh)
        self.assertEqual(len(rules), 29)
        for key, rule in rules.items():
            self.assertEqual(rule, {"punishment": "off", "delete": False})
        self.assertFalse(fresh["block_links"])
        self.assertTrue(fresh["flood_protection"])

    async def test_durations_ui_and_multi_unit_parser(self):
        from media_block.ui import format_media_durations_text, generate_media_durations_keyboard, handle_media_block_dm_input

        self.assertEqual(
            bot.parse_custom_duration_input("3 month 2 days 12 hours 4 minutes 34 seconds"),
            3 * 2592000 + 2 * 86400 + 12 * 3600 + 4 * 60 + 34,
        )
        self.assertEqual(bot.parse_custom_duration_input("1h 30m"), 5400)
        self.assertIsNone(bot.parse_custom_duration_input("29 seconds"))
        self.assertIsNone(bot.parse_custom_duration_input("366 days"))
        self.assertEqual(bot.parse_custom_duration_input("off"), 0)

        s = copy.deepcopy(bot.DEFAULT_CHAT_CONFIG)
        txt = format_media_durations_text("My Group", s)
        self.assertIn("Mute Duration:", txt)
        self.assertIn("15 minutes", txt)
        kb = generate_media_durations_keyboard(self.chat_a, s, page=1, is_dm=True)
        for row in kb.inline_keyboard:
            for btn in row:
                self.assertNotIn("...", btn.text)
                self.assertLessEqual(len(btn.text), 22)

        # Custom duration prompt + Cancel flow
        fake_bot = make_fake_bot()
        pending = {}
        q_prompt = MagicMock()
        q_prompt.from_user = SimpleNamespace(id=1001)
        q_prompt.message = MagicMock()
        q_prompt.message.edit_text = AsyncMock()
        q_prompt.answer = AsyncMock()
        await handle_media_block_callback(
            q_prompt, fake_bot, self.chat_a, ["dm", "mb", "custm", str(self.chat_a), "1"],
            s, "My Group", True, AsyncMock(return_value=True), pending, AsyncMock()
        )
        self.assertIn(1001, pending)
        sent_prompt = q_prompt.message.edit_text.call_args.args[0]
        self.assertIn("Send now the duration of the chosen punishment", sent_prompt)
        self.assertIn("3 month 2 days 12 hours 4 minutes 34 seconds", sent_prompt)
        reply_kb = q_prompt.message.edit_text.call_args.kwargs["reply_markup"]
        self.assertEqual(reply_kb.inline_keyboard[0][0].text, "❌ Cancel")

        # Cancel clears pending state and restores duration menu
        await handle_media_block_callback(
            q_prompt, fake_bot, self.chat_a, ["dm", "mb", "durcancel", str(self.chat_a), "1"],
            s, "My Group", True, AsyncMock(return_value=True), pending, AsyncMock()
        )
        self.assertNotIn(1001, pending)

        # Valid DM input updates field atomically
        dm_msg = make_msg(chat_id=1001, user_id=1001, text="3 month 2 days 12 hours 4 minutes 34 seconds")
        dm_sender = AsyncMock()
        handled = await handle_media_block_dm_input(
            dm_msg, fake_bot, self.chat_a, "mb_custb_1", s, "My Group",
            pending, AsyncMock(return_value=True), dm_sender, bot.parse_custom_duration_input
        )
        self.assertTrue(handled)
        self.assertEqual(s["media_ban_duration"], 3 * 2592000 + 2 * 86400 + 12 * 3600 + 4 * 60 + 34)

    async def test_media_target_members_admins_both_modes_and_persistence(self):
        fake_bot = make_fake_bot()
        bot.CHAT_SETTINGS[self.chat_a] = copy.deepcopy(bot.DEFAULT_CHAT_CONFIG)
        s = bot.CHAT_SETTINGS[self.chat_a]
        set_category_punishment(s, "sticker", "warn")
        toggle_category_delete(s, "sticker")

        # 1. Switch target scope via UI callback -> admins -> rollback check -> both
        q = MagicMock()
        q.from_user = SimpleNamespace(id=1001)
        q.message = MagicMock()
        q.message.edit_text = AsyncMock()
        q.answer = AsyncMock()
        await handle_media_block_callback(
            q, fake_bot, self.chat_a, ["dm", "mb", "scope", str(self.chat_a), "2", "admins"],
            s, "My Group", True, AsyncMock(return_value=True), {}, AsyncMock()
        )
        self.assertEqual(s["media_target"], "admins")
        self.assertIn("Admins", q.message.edit_text.call_args.args[0])

        # Failed DB rollback keeps "admins"
        await handle_media_block_callback(
            q, fake_bot, self.chat_a, ["dm", "mb", "scope", str(self.chat_a), "2", "both"],
            s, "My Group", True, AsyncMock(return_value=False), {}, AsyncMock()
        )
        self.assertEqual(s["media_target"], "admins")

        # Admin sticker blocked when target=='admins', regular member allowed!
        admin_stk = make_msg(chat_id=self.chat_a, user_id=2001, msg_id=6101, sticker=SimpleNamespace(file_unique_id="stk_a1", is_animated=False, is_video=False))
        member_stk = make_msg(chat_id=self.chat_a, user_id=3001, msg_id=6102, sticker=SimpleNamespace(file_unique_id="stk_m1", is_animated=False, is_video=False))
        with patch.object(bot, "check_admin_rights", new=AsyncMock(side_effect=lambda b, cid, uid, **kw: uid == 2001)), \
             patch.object(bot.PROFILE_INSPECTOR, "get_profile", new=AsyncMock(return_value=ProfileSnapshot(user_id=3001, bio_available=False, channel_available=False))):
            await bot.message_media_and_link_interceptor(admin_stk, fake_bot)
            await bot.message_media_and_link_interceptor(member_stk, fake_bot)
        admin_stk.delete.assert_awaited_once()
        member_stk.delete.assert_not_awaited()
        self.assertEqual(bot.WARN_CACHE[self.chat_a].get(2001, 0), 1)
        self.assertEqual(bot.WARN_CACHE[self.chat_a].get(3001, 0), 0)

        # Switch to 'both' -> both admin & member checked!
        await handle_media_block_callback(
            q, fake_bot, self.chat_a, ["dm", "mb", "scope", str(self.chat_a), "2", "both"],
            s, "My Group", True, AsyncMock(return_value=True), {}, AsyncMock()
        )
        self.assertEqual(s["media_target"], "both")
        admin_stk2 = make_msg(chat_id=self.chat_a, user_id=2001, msg_id=6103, sticker=SimpleNamespace(file_unique_id="stk_a2", is_animated=False, is_video=False))
        member_stk2 = make_msg(chat_id=self.chat_a, user_id=3001, msg_id=6104, sticker=SimpleNamespace(file_unique_id="stk_m2", is_animated=False, is_video=False))
        with patch.object(bot, "check_admin_rights", new=AsyncMock(side_effect=lambda b, cid, uid, **kw: uid == 2001)), \
             patch.object(bot.PROFILE_INSPECTOR, "get_profile", new=AsyncMock(return_value=ProfileSnapshot(user_id=3001, bio_available=False, channel_available=False))):
            await bot.message_media_and_link_interceptor(admin_stk2, fake_bot)
            await bot.message_media_and_link_interceptor(member_stk2, fake_bot)
        admin_stk2.delete.assert_awaited_once()
        member_stk2.delete.assert_awaited_once()

        # Model roundtrip preserves media_target
        restored = ChatSettingsModel.from_in_memory_dict(self.chat_a, "My Group", s).to_in_memory_dict()
        self.assertEqual(restored["media_target"], "both")


if __name__ == "__main__":
    unittest.main(verbosity=2)
