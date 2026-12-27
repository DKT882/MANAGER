import unittest

from database.models import ChatSettingsModel, AcceptedMemberModel
import bot


class TestAcceptedMembersAndPMWelcome(unittest.TestCase):
    def test_chat_settings_model_pm_welcome(self):
        settings = ChatSettingsModel(
            chat_id=-100123456789,
            welcome_pm_enabled=True,
            welcome_pm_msg="Custom PM: Hello {name} for {chat_title}"
        )
        self.assertTrue(settings.welcome_pm_enabled)
        self.assertIn("Custom PM", settings.welcome_pm_msg)

        in_mem = settings.to_in_memory_dict()
        self.assertTrue(in_mem["welcome_pm_enabled"])
        self.assertEqual(in_mem["welcome_pm_msg"], "Custom PM: Hello {name} for {chat_title}")

        restored = ChatSettingsModel.from_in_memory_dict(-100123456789, "Test Group", in_mem)
        self.assertTrue(restored.welcome_pm_enabled)
        self.assertEqual(restored.welcome_pm_msg, in_mem["welcome_pm_msg"])

    def test_accepted_member_model(self):
        member = AcceptedMemberModel(
            user_id=12345678,
            first_name="Alice",
            username="alice_tg",
            full_name="Alice Wonder",
            chat_ids=[-100111, -100222],
            chat_titles=["Alpha Group", "Beta Group"],
            accept_count=2,
        )
        self.assertEqual(member.user_id, 12345678)
        self.assertEqual(len(member.chat_ids), 2)
        self.assertEqual(member.status, "active")

    def test_default_chat_config(self):
        self.assertIn("welcome_pm_enabled", bot.DEFAULT_CHAT_CONFIG)
        self.assertFalse(bot.DEFAULT_CHAT_CONFIG["welcome_pm_enabled"])
        self.assertIn("welcome_pm_msg", bot.DEFAULT_CHAT_CONFIG)

    def test_welcome_menu_formatting(self):
        s = bot.DEFAULT_CHAT_CONFIG.copy()
        s["welcome_pm_enabled"] = True
        s["welcome_pm_msg"] = "Welcome PM Test {name}"
        text = bot.format_welcome_text("My Group", s)
        self.assertIn("Join Request Private DM", text)
        self.assertIn("Welcome PM Test", text)

        kb = bot.generate_welcome_keyboard(-100123456, is_dm=True)
        btn_data = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        self.assertTrue(any("toggle:welcome_pm_enabled" in d for d in btn_data))
        self.assertTrue(any("cust:welcome_pm" in d for d in btn_data))

    def test_approval_menu_formatting(self):
        s = bot.DEFAULT_CHAT_CONFIG.copy()
        text = bot.format_approval_text("My Group", s)
        self.assertIn("Join Request Approval Mode", text)
        self.assertIn("Private DM Welcome", text)

        kb = bot.generate_approval_keyboard(-100123456, is_dm=False)
        btn_data = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        self.assertTrue(any("toggle:approval_auto" in d for d in btn_data))
        self.assertTrue(any("toggle:welcome_pm_enabled" in d for d in btn_data))
        self.assertTrue(any("cust:welcome_pm" in d for d in btn_data))

    def test_members_menu_formatting(self):
        bot.ACCEPTED_MEMBERS_CACHE.clear()
        bot.ACCEPTED_MEMBERS_CACHE[999001] = {
            "user_id": 999001,
            "full_name": "Test User",
            "chat_ids": [-100555],
            "chat_titles": ["Test Chat"],
        }
        s = bot.DEFAULT_CHAT_CONFIG.copy()
        text = bot.format_members_text("Test Chat", s, chat_id=-100555)
        self.assertIn("Accepted Members (This Chat)", text)
        self.assertIn("1", text)

        kb = bot.generate_members_keyboard(-100555, is_dm=True)
        btn_data = [btn.callback_data for row in kb.inline_keyboard for btn in row]
        self.assertTrue(any("bcast_chat" in d for d in btn_data))
        self.assertTrue(any("bcast_all" in d for d in btn_data))

    def test_render_dashboard_html(self):
        html = bot.render_members_dashboard_html()
        self.assertIn("Manager Bot Console", html)
        self.assertIn("Global Unified Accepted Members Registry", html)
        self.assertIn("/api/members", html)
        self.assertIn("/api/broadcast", html)
        self.assertIn("Send Broadcast", html)

    def test_cors_headers_defined(self):
        self.assertIn("Access-Control-Allow-Origin", bot.CORS_HEADERS)
        self.assertEqual(bot.CORS_HEADERS["Access-Control-Allow-Origin"], "*")

    def test_warn_and_duplicate_settings_model(self):
        settings = ChatSettingsModel(
            chat_id=-100999888,
            warnings={
                "auto_warn_enabled": False,
                "warn_on_duplicate": True,
                "duplicate_limit": 4,
                "duplicate_window": 45,
                "warn_on_flood": True,
                "warn_limit": 5,
            }
        )
        self.assertFalse(settings.warnings.auto_warn_enabled)
        self.assertTrue(settings.warnings.warn_on_duplicate)
        self.assertEqual(settings.warnings.duplicate_limit, 4)
        self.assertEqual(settings.warnings.duplicate_window, 45)
        self.assertTrue(settings.warnings.warn_on_flood)

        in_mem = settings.to_in_memory_dict()
        self.assertFalse(in_mem["auto_warn_enabled"])
        self.assertTrue(in_mem["warn_on_duplicate"])
        self.assertEqual(in_mem["duplicate_limit"], 4)
        self.assertEqual(in_mem["duplicate_window"], 45)
        self.assertTrue(in_mem["warn_on_flood"])

        restored = ChatSettingsModel.from_in_memory_dict(-100999888, "Warn Test Group", in_mem)
        self.assertFalse(restored.warnings.auto_warn_enabled)
        self.assertTrue(restored.warnings.warn_on_duplicate)
        self.assertEqual(restored.warnings.duplicate_limit, 4)
        self.assertEqual(restored.warnings.duplicate_window, 45)
        self.assertTrue(restored.warnings.warn_on_flood)

    def test_warn_menu_formatting_and_keyboard(self):
        s = bot.DEFAULT_CHAT_CONFIG.copy()
        s["auto_warn_enabled"] = True
        s["warn_on_duplicate"] = True
        s["duplicate_limit"] = 3
        s["duplicate_window"] = 30
        s["warn_on_flood"] = True

        text = bot.format_warn_text("Test Warn Chat", s)
        self.assertIn("Master Auto-Warn", text)
        self.assertIn("Warn on Duplicates", text)
        self.assertIn("<code>3x</code> in <code>30s</code>", text)
        self.assertIn("Warn on Message Flood", text)

        kb = bot.generate_warn_keyboard(-100999888, is_dm=False)
        btn_data = [btn.callback_data for row in kb.inline_keyboard for btn in row if btn.callback_data]
        self.assertTrue(any("warn_toggle_auto" in d for d in btn_data))
        self.assertTrue(any("warn_toggle_dup" in d for d in btn_data))
        self.assertTrue(any("warn_dup_limit_cycle" in d for d in btn_data))
        self.assertTrue(any("warn_dup_win_cycle" in d for d in btn_data))
        self.assertTrue(any("warn_toggle_flood" in d for d in btn_data))

    def test_duplicate_cache_and_config(self):
        self.assertIn("auto_warn_enabled", bot.DEFAULT_CHAT_CONFIG)
        self.assertTrue(bot.DEFAULT_CHAT_CONFIG["auto_warn_enabled"])
        self.assertIn("warn_on_duplicate", bot.DEFAULT_CHAT_CONFIG)
        self.assertTrue(bot.DEFAULT_CHAT_CONFIG["warn_on_duplicate"])
        self.assertIn("duplicate_limit", bot.DEFAULT_CHAT_CONFIG)
        self.assertIn("duplicate_window", bot.DEFAULT_CHAT_CONFIG)
        self.assertIn("warn_on_flood", bot.DEFAULT_CHAT_CONFIG)
        self.assertIsInstance(bot.DUPLICATE_CACHE, dict)

    def test_antispam_toggle_and_model(self):
        self.assertIn("antispam_enabled", bot.DEFAULT_CHAT_CONFIG)
        self.assertTrue(bot.DEFAULT_CHAT_CONFIG["antispam_enabled"])

        settings = ChatSettingsModel(
            chat_id=-100777666,
            antispam_enabled=False
        )
        self.assertFalse(settings.antispam_enabled)
        in_mem = settings.to_in_memory_dict()
        self.assertFalse(in_mem["antispam_enabled"])
        restored = ChatSettingsModel.from_in_memory_dict(-100777666, "Antispam Test", in_mem)
        self.assertFalse(restored.antispam_enabled)

        s = bot.DEFAULT_CHAT_CONFIG.copy()
        s["antispam_enabled"] = False
        text = bot.format_antispam_text("Test Chat", s)
        self.assertIn("DISABLED", text)

        kb = bot.generate_antispam_keyboard(-100777666, is_dm=False)
        btn_data = [btn.callback_data for row in kb.inline_keyboard for btn in row if btn.callback_data]
        self.assertTrue(any("toggle:antispam_enabled" in d for d in btn_data))

    def test_dm_group_switcher_button_replaces_language(self):
        self.assertIsInstance(bot.LAST_DM_SETTINGS_MSG, dict)
        self.assertNotIn("lang", bot.DEFAULT_CHAT_CONFIG)

        # Page 1 checks
        kb_page1_dm = bot.generate_settings_page1_keyboard(-100777, is_dm=True)
        btn_data_p1 = [btn.callback_data for row in kb_page1_dm.inline_keyboard for btn in row if btn.callback_data]
        self.assertIn("dm:switch_group", btn_data_p1)
        self.assertFalse(any("lang" in d for d in btn_data_p1))

        # Page 2 checks
        kb_page2_dm = bot.generate_settings_page2_keyboard(-100777, is_dm=True)
        btn_data_p2 = [btn.callback_data for row in kb_page2_dm.inline_keyboard for btn in row if btn.callback_data]
        self.assertIn("dm:switch_group", btn_data_p2)
        self.assertFalse(any("lang" in d for d in btn_data_p2))

        # In group chat, switch_group is also in the exact language position
        kb_page1_gc = bot.generate_settings_page1_keyboard(-100777, is_dm=False)
        btn_data_gc = [btn.callback_data for row in kb_page1_gc.inline_keyboard for btn in row if btn.callback_data]
        self.assertIn("dm:switch_group", btn_data_gc)
        self.assertFalse(any("lang" in d for d in btn_data_gc))

    def test_dispatch_private_welcome_dm(self):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock

        mock_bot = MagicMock()
        mock_bot.send_message = AsyncMock()

        mock_user = MagicMock()
        mock_user.id = 5018082627
        mock_user.full_name = "DKT Secondary"
        mock_user.first_name = "DKT"
        mock_user.username = "dkt_test"
        mock_user.mention_html.return_value = "<a href='tg://user?id=5018082627'>DKT</a>"

        settings = {
            "welcome_pm_enabled": True,
            "welcome_pm_msg": "Hello {name}, welcome to {chat_title}!"
        }

        # Test successful delivery
        res = asyncio.run(bot.dispatch_private_welcome_dm(
            mock_bot, -100999, mock_user, "VIP Group", settings
        ))
        self.assertTrue(res)
        mock_bot.send_message.assert_called_once()
        self.assertEqual(mock_bot.send_message.call_args[1]["chat_id"], 5018082627)
        self.assertIn("Hello DKT Secondary", mock_bot.send_message.call_args[1]["text"])

        # Test disabled
        settings["welcome_pm_enabled"] = False
        res2 = asyncio.run(bot.dispatch_private_welcome_dm(
            mock_bot, -100999, mock_user, "VIP Group", settings
        ))
        self.assertFalse(res2)

    def test_json_serial_and_members_api(self):
        import json
        from datetime import datetime, timezone, date

        now_dt = datetime.now(timezone.utc)
        today_d = date.today()
        payload = {
            "status": "ok",
            "dt": now_dt,
            "d": today_d
        }
        # Should not raise TypeError: Object of type datetime is not JSON serializable
        json_output = json.dumps(payload, default=bot.json_serial)
        self.assertIn(now_dt.isoformat()[:10], json_output)
        self.assertIn(today_d.isoformat(), json_output)

    def test_html_caching_and_keepalive(self):
        import asyncio
        h1 = bot.render_members_dashboard_html()
        h2 = bot.render_members_dashboard_html()
        self.assertIs(h1, h2)
        self.assertTrue(asyncio.iscoroutinefunction(bot.render_keepalive_worker))

    def test_wipe_trigger_preserves_dm_commands(self):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock
        from aiogram.enums import ChatType

        # Mock private chat message
        dm_msg = MagicMock()
        dm_msg.chat.type = ChatType.PRIVATE
        dm_msg.delete = AsyncMock()

        asyncio.run(bot.wipe_trigger(dm_msg))
        # delete() MUST NOT be called in private chat
        dm_msg.delete.assert_not_called()

        # Mock group chat message
        group_msg = MagicMock()
        group_msg.chat.type = ChatType.SUPERGROUP
        group_msg.delete = AsyncMock()

        asyncio.run(bot.wipe_trigger(group_msg))
        # delete() MUST be called in group chat
        group_msg.delete.assert_called_once()

    def test_chat_join_request_sends_dm_before_approving(self):
        import asyncio
        from unittest.mock import AsyncMock, MagicMock

        mock_bot = MagicMock()
        call_order = []

        async def fake_send_message(*args, **kwargs):
            call_order.append("send_message")
            return MagicMock()

        async def fake_approve(*args, **kwargs):
            call_order.append("approve_chat_join_request")
            return True

        mock_bot.send_message = AsyncMock(side_effect=fake_send_message)
        mock_bot.approve_chat_join_request = AsyncMock(side_effect=fake_approve)

        # Configure chat settings
        chat_id = -100555666
        bot.CHAT_SETTINGS[chat_id] = {
            "approval_auto": True,
            "welcome_pm_enabled": True,
            "welcome_pm_msg": "Welcome {name}!"
        }
        bot._LAST_DM_SENT_TS.clear()

        # Build join request
        mock_user = MagicMock()
        mock_user.id = 8881234
        mock_user.full_name = "New Applicant"
        mock_user.first_name = "New"
        mock_user.username = "new_applicant"
        mock_user.mention_html.return_value = "New"

        req = MagicMock()
        req.chat.id = chat_id
        req.chat.title = "Test Approvals"
        req.from_user = mock_user

        asyncio.run(bot.handle_chat_join_request(req, mock_bot))

        # Critical verification: send_message must be called BEFORE approve_chat_join_request!
        self.assertIn("send_message", call_order)
        self.assertIn("approve_chat_join_request", call_order)
        dm_idx = call_order.index("send_message")
        approve_idx = call_order.index("approve_chat_join_request")
        self.assertLess(dm_idx, approve_idx, "Private DM MUST be dispatched BEFORE approving join request!")

    def test_auto_approve_join_request_retries_and_permission_alert(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock, patch
        from aiogram.enums import ChatType
        from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
        from aiogram.types import ChatMemberAdministrator, ChatMemberOwner, User

        async def _run():
            chat_id = -100777888
            bot._HYDRATED_SETTINGS_CHATS.add(chat_id)
            bot._APPROVAL_WARN_LAST_TS.pop(chat_id, None)
            bot.CHAT_SETTINGS[chat_id] = bot.DEFAULT_CHAT_CONFIG.copy()
            bot.CHAT_SETTINGS[chat_id]["approval_auto"] = False

            owner = User(id=10, is_bot=False, first_name="Owner")
            bot_user = User(id=999, is_bot=True, first_name="Manager", username="ManagerBot")

            mock_bot = MagicMock()
            mock_bot.id = 999
            mock_bot.get_me = AsyncMock(return_value=bot_user)
            mock_bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=1))

            # Bot is admin WITHOUT can_invite_users -> toggle ON warns admin in alert!
            bot_admin_no_invite = MagicMock(spec=ChatMemberAdministrator, user=bot_user, can_invite_users=False)
            mock_bot.get_chat_member = AsyncMock(
                side_effect=lambda chat_id, user_id: (
                    ChatMemberOwner(user=owner, is_anonymous=False) if user_id == 10 else bot_admin_no_invite
                )
            )

            q = MagicMock()
            q.data = f"dm:toggle:approval_auto:{chat_id}:approval"
            q.from_user = owner
            q.answer = AsyncMock()
            q.message = MagicMock()
            q.message.chat = SimpleNamespace(id=10, type=ChatType.PRIVATE)
            q.message.sender_chat = None
            q.message.message_id = 50
            q.message.edit_text = AsyncMock()

            await bot.handle_settings_callback(q, mock_bot)
            self.assertTrue(bot.CHAT_SETTINGS[chat_id]["approval_auto"])
            q.answer.assert_awaited()
            self.assertTrue(q.answer.await_args.kwargs.get("show_alert"))
            self.assertIn("Invite Users", q.answer.await_args.args[0])

            # RetryAfter on first attempt -> retries and approves join request
            attempts = [0]

            async def flaky_approve(chat_id, user_id):
                attempts[0] += 1
                if attempts[0] == 1:
                    raise TelegramRetryAfter(method=MagicMock(), message="Flood", retry_after=0)
                return True

            mock_bot.approve_chat_join_request = AsyncMock(side_effect=flaky_approve)
            applicant = User(id=445566, is_bot=False, first_name="Applicant", username="appuser")
            req = MagicMock()
            req.chat = SimpleNamespace(id=chat_id, title="Auto Accept Group")
            req.from_user = applicant
            req.bio = None

            with patch("asyncio.sleep", new=AsyncMock()):
                await bot.handle_chat_join_request(req, mock_bot)
            self.assertEqual(attempts[0], 2)

            # Permission error -> logs and notifies group once
            mock_bot.approve_chat_join_request = AsyncMock(
                side_effect=TelegramBadRequest(method=MagicMock(), message="Bad Request: CHAT_ADMIN_REQUIRED")
            )
            mock_bot.send_message.reset_mock()
            await bot.handle_chat_join_request(req, mock_bot)
            self.assertTrue(
                any("Invite Users" in c.kwargs.get("text", "") for c in mock_bot.send_message.await_args_list)
            )

        asyncio.run(_run())

    def test_msglength_model_and_defaults(self):
        self.assertIn("max_message_length", bot.DEFAULT_CHAT_CONFIG)
        self.assertIn("msg_length_action", bot.DEFAULT_CHAT_CONFIG)
        self.assertEqual(bot.DEFAULT_CHAT_CONFIG["msg_length_action"], "delete")

        model = ChatSettingsModel(
            chat_id=-100999,
            max_message_length=1500,
            msg_length_action="warn"
        )
        self.assertEqual(model.max_message_length, 1500)
        self.assertEqual(model.msg_length_action, "warn")

        d = model.to_in_memory_dict()
        self.assertEqual(d["max_message_length"], 1500)
        self.assertEqual(d["msg_length_action"], "warn")

        restored = ChatSettingsModel.from_in_memory_dict(-100999, "Test Chat", d)
        self.assertEqual(restored.max_message_length, 1500)
        self.assertEqual(restored.msg_length_action, "warn")

    def test_msglength_menu_formatting_and_keyboard(self):
        chat_id = -100444555
        bot.CHAT_SETTINGS[chat_id] = {
            "max_message_length": 1000,
            "msg_length_action": "warn"
        }
        text = bot.format_msglength_text("My Test Group", bot.CHAT_SETTINGS[chat_id])
        self.assertIn("Message Length Limit", text)
        self.assertIn("1000 characters", text)
        self.assertIn("WARN", text)

        kb = bot.generate_msglength_keyboard(chat_id, is_dm=True)
        all_buttons = [btn for row in kb.inline_keyboard for btn in row]
        callback_datas = [btn.callback_data for btn in all_buttons]
        button_texts = [btn.text for btn in all_buttons]

        # Preset checking
        self.assertTrue(any("dm:setlen:100:" in d for d in callback_datas))
        self.assertTrue(any("dm:setlen:500:" in d for d in callback_datas))
        self.assertTrue(any("dm:setlen:1000:" in d for d in callback_datas))
        self.assertTrue(any("dm:setlen:4000:" in d for d in callback_datas))
        self.assertTrue(any("🟢 1000" in t for t in button_texts))

        # Action toggle and custom buttons
        self.assertTrue(any("dm:cycle:msg_length_action:" in d for d in callback_datas))
        self.assertTrue(any("dm:cust:msglength:" in d for d in callback_datas))
        self.assertTrue(any("dm:page:2:" in d for d in callback_datas))

    def test_duration_formatting_and_parsing(self):
        self.assertEqual(bot.format_duration(0), "Permanent")
        self.assertEqual(bot.format_duration(0, zero_label="Never"), "Never")
        self.assertEqual(bot.format_duration(900), "15m")
        self.assertEqual(bot.format_duration(86400), "1d")
        self.assertEqual(bot.format_duration(604800), "1w")
        self.assertEqual(bot.format_duration(5184000), "2mo")
        self.assertEqual(bot.format_duration_long(5184000), "2 months")

        self.assertEqual(bot.parse_custom_duration_input("1d"), 86400)
        self.assertEqual(bot.parse_custom_duration_input("1w"), 604800)
        self.assertEqual(bot.parse_custom_duration_input("2mo"), 5184000)
        self.assertEqual(bot.parse_custom_duration_input("2M"), 5184000)
        self.assertEqual(bot.parse_custom_duration_input("15m"), 900)
        self.assertEqual(bot.parse_custom_duration_input("0"), 0)
        self.assertEqual(bot.parse_custom_duration_input("never"), 0)
        self.assertIsNone(bot.parse_custom_duration_input("invalid_dur"))

    def test_warndur_and_expiry_menus_and_model(self):
        # Permanent duration (0) must validate cleanly without Pydantic ge=60 error
        model = ChatSettingsModel.from_in_memory_dict(
            -100777888,
            "Duration Test Group",
            {"warn_duration": 0, "warn_expiry": 604800}
        )
        self.assertEqual(model.warnings.warn_duration, 0)
        self.assertEqual(model.warnings.warn_expiry, 604800)
        mem = model.to_in_memory_dict()
        self.assertEqual(mem["warn_duration"], 0)
        self.assertEqual(mem["warn_expiry"], 604800)

        chat_id = -100777888
        bot.CHAT_SETTINGS[chat_id]["warn_duration"] = 5184000  # 2mo
        bot.CHAT_SETTINGS[chat_id]["warn_expiry"] = 604800    # 1w

        dur_text, dur_kb = bot.render_submenu("warndur", "Duration Test", bot.CHAT_SETTINGS[chat_id], chat_id, is_dm=True)
        self.assertIn("2 months", dur_text)
        dur_cb = [btn.callback_data for row in dur_kb.inline_keyboard for btn in row if btn.callback_data]
        dur_labels = [btn.text for row in dur_kb.inline_keyboard for btn in row]
        self.assertTrue(any("dm:setwarndur:86400:" in d for d in dur_cb))
        self.assertTrue(any("dm:setwarndur:604800:" in d for d in dur_cb))
        self.assertTrue(any("dm:setwarndur:5184000:" in d for d in dur_cb))
        self.assertTrue(any("🟢 2mo" in t for t in dur_labels))
        self.assertTrue(any("dm:cust:warndur:" in d for d in dur_cb))

        exp_text, exp_kb = bot.render_submenu("warnexpiry", "Duration Test", bot.CHAT_SETTINGS[chat_id], chat_id, is_dm=True)
        self.assertIn("1 week", exp_text)
        exp_cb = [btn.callback_data for row in exp_kb.inline_keyboard for btn in row if btn.callback_data]
        exp_labels = [btn.text for row in exp_kb.inline_keyboard for btn in row]
        self.assertTrue(any("dm:setwarnexp:604800:" in d for d in exp_cb))
        self.assertTrue(any("🟢 1w" in t for t in exp_labels))
        self.assertTrue(any("dm:cust:warnexpiry:" in d for d in exp_cb))

    def test_warn_counter_increments_and_db_fallback(self):
        import asyncio
        import time
        from unittest.mock import AsyncMock, MagicMock, patch

        chat_id = -100666777
        user_id = 555444333
        bot.WARN_CACHE.clear()
        bot.WARN_TIMESTAMPS.clear()
        bot.CHAT_SETTINGS[chat_id] = {
            **bot.DEFAULT_CHAT_CONFIG,
            "warn_limit": 3,
            "warn_action": "mute",
            "warn_duration": 86400,
            "warn_expiry": 0,
            "auto_warn_enabled": True,
        }
        bot.CHAT_TITLES[chat_id] = "Warn Sequence Group"

        sent_texts = []
        recorded_counts = []

        mock_bot = MagicMock()
        mock_bot.id = 999000

        async def fake_send_message(chat_id, text, **kwargs):
            sent_texts.append(text)
            return MagicMock()

        mock_bot.send_message = AsyncMock(side_effect=fake_send_message)
        mock_bot.restrict_chat_member = AsyncMock(return_value=True)

        target_user = MagicMock()
        target_user.id = user_id
        target_user.full_name = "Test Member"
        target_user.username = "test_member"

        def fake_record_warn(cid, uid, admin_id, reason, current_count):
            recorded_counts.append(current_count)

        with patch.object(bot.DatabaseService, "get_user_warn_state", new=AsyncMock(return_value=(0, None))), \
             patch.object(bot.DatabaseService, "record_warn_background", side_effect=fake_record_warn), \
             patch.object(bot.DatabaseService, "log_moderation_background"):

            async def run_seq():
                # 1st warn -> 1/3
                await bot.issue_warn_and_notify(mock_bot, chat_id, target_user, 111, "Violation 1")
                # 2nd warn -> 2/3
                await bot.issue_warn_and_notify(mock_bot, chat_id, target_user, 111, "Violation 2")
                # 3rd warn -> ceiling reached (punish & reset)
                await bot.issue_warn_and_notify(mock_bot, chat_id, target_user, 111, "Violation 3")

            asyncio.run(run_seq())

        self.assertEqual(recorded_counts, [1, 2, 0])
        self.assertIn("1/3", sent_texts[0])
        self.assertIn("2/3", sent_texts[1])
        self.assertIn("WARNING CEILING REACHED", sent_texts[2])
        self.assertEqual(bot.WARN_CACHE[chat_id].get(user_id, 0), 0)
        mock_bot.restrict_chat_member.assert_awaited_once()

        # Verify cache-miss restores persisted DB count instead of restarting at 1/3
        bot.WARN_CACHE.clear()
        bot.WARN_TIMESTAMPS.clear()
        sent_texts.clear()
        with patch.object(bot.DatabaseService, "get_user_warn_state", new=AsyncMock(return_value=(1, time.time()))), \
             patch.object(bot.DatabaseService, "record_warn_background", side_effect=fake_record_warn), \
             patch.object(bot.DatabaseService, "log_moderation_background"):
            asyncio.run(bot.issue_warn_and_notify(mock_bot, chat_id, target_user, 111, "After Cache Miss"))

        self.assertIn("2/3", sent_texts[0])
        self.assertEqual(bot.WARN_CACHE[chat_id][user_id], 2)

    def test_pydantic_failfast_hash_compatibility(self):
        """Verify Pydantic FailFast has __hash__ defined and works in typing.Annotated / Union."""
        from typing import Annotated
        from pydantic import Tag, FailFast

        ff = FailFast()
        # Verify FailFast is hashable
        self.assertIsNotNone(getattr(FailFast, "__hash__", None))
        h = hash(ff)
        self.assertIsInstance(h, int)

        # Verify Union deduplication does not raise TypeError: unhashable type: 'FailFast'
        t1 = Annotated[str, Tag("str")]
        t2 = Annotated[list, FailFast(), Tag("list")]
        union_type = t1 | t2
        self.assertIsNotNone(union_type)

    def test_promote_powers_model_roundtrip(self):
        """Verify default_promote_perms and admin_custom_perms serialize & deserialize cleanly."""
        custom_defaults = {
            "can_delete_messages": True,
            "can_restrict_members": False,
            "can_pin_messages": True,
            "can_invite_users": False,
            "can_manage_video_chats": True,
            "can_change_info": False,
            "can_manage_topics": False,
            "can_promote_members": False,
            "is_anonymous": False,
        }
        custom_admins = {
            "900123": {
                "name": "Alice Mod",
                "username": "alice_mod",
                "perms": {
                    "can_delete_messages": True,
                    "can_restrict_members": True,
                    "can_pin_messages": False,
                    "can_invite_users": False,
                    "can_manage_video_chats": False,
                    "can_change_info": False,
                    "can_manage_topics": False,
                    "can_promote_members": True,
                    "is_anonymous": False,
                },
                "updated_at": 1700000000,
            }
        }
        model = ChatSettingsModel(
            chat_id=-100999888,
            default_promote_perms=custom_defaults,
            admin_custom_perms=custom_admins,
        )
        mem = model.to_in_memory_dict()
        self.assertTrue(mem["default_promote_perms"]["can_manage_video_chats"])
        self.assertFalse(mem["default_promote_perms"]["can_restrict_members"])
        self.assertIn("900123", mem["admin_custom_perms"])
        self.assertTrue(mem["admin_custom_perms"]["900123"]["perms"]["can_promote_members"])

        restored = ChatSettingsModel.from_in_memory_dict(-100999888, "Powers Chat", mem)
        self.assertTrue(restored.default_promote_perms["can_manage_video_chats"])
        self.assertFalse(restored.default_promote_perms["can_restrict_members"])
        self.assertEqual(restored.admin_custom_perms["900123"]["name"], "Alice Mod")
        self.assertTrue(restored.admin_custom_perms["900123"]["perms"]["can_promote_members"])

    def test_promote_command_uses_default_and_per_admin_powers(self):
        """Verify /promote applies default powers and respects per-admin custom overrides."""
        import asyncio
        from unittest.mock import AsyncMock, MagicMock, patch

        chat_id = -100777666555
        bot.CHAT_SETTINGS.pop(chat_id, None)
        s = bot.CHAT_SETTINGS[chat_id]
        s["default_promote_perms"] = {
            "can_delete_messages": True,
            "can_restrict_members": True,
            "can_pin_messages": False,
            "can_invite_users": True,
            "can_manage_video_chats": False,
            "can_change_info": False,
            "can_manage_topics": False,
            "can_promote_members": False,
            "is_anonymous": False,
        }
        s["admin_custom_perms"] = {
            "555002": {
                "name": "Special Admin",
                "username": "special_adm",
                "perms": {
                    "can_delete_messages": False,
                    "can_restrict_members": False,
                    "can_pin_messages": True,
                    "can_invite_users": False,
                    "can_manage_video_chats": True,
                    "can_change_info": True,
                    "can_manage_topics": False,
                    "can_promote_members": True,
                    "is_anonymous": False,
                },
                "updated_at": 1700000000,
            }
        }

        mock_bot = MagicMock()
        mock_bot.promote_chat_member = AsyncMock(return_value=True)
        mock_bot.set_chat_administrator_custom_title = AsyncMock(return_value=True)

        def make_msg(target_uid, target_name, with_reply=True):
            msg = MagicMock()
            msg.chat.id = chat_id
            msg.from_user = MagicMock(id=111000)
            msg.sender_chat = None
            msg.entities = []
            msg.answer = AsyncMock()
            msg.delete = AsyncMock()
            if with_reply:
                msg.reply_to_message = MagicMock()
                msg.reply_to_message.from_user = MagicMock(id=target_uid, full_name=target_name, username=None)
                msg.reply_to_message.sender_chat = None
            else:
                msg.reply_to_message = None
            return msg

        cmd = MagicMock(args=None)

        with patch.object(bot, "check_admin_rights", new=AsyncMock(return_value=True)), \
             patch.object(bot, "wipe_trigger", new=AsyncMock()), \
             patch.object(bot.DatabaseService, "log_moderation_background"):
            # 1. Default promote powers for user 555001 (no tag)
            msg1 = make_msg(555001, "Regular New Admin")
            asyncio.run(bot.handle_promote(msg1, cmd, mock_bot))
            call1 = mock_bot.promote_chat_member.await_args_list[0].kwargs
            self.assertEqual(call1["user_id"], 555001)
            self.assertTrue(call1["can_delete_messages"])
            self.assertTrue(call1["can_restrict_members"])
            self.assertFalse(call1["can_pin_messages"])
            self.assertTrue(call1["can_invite_users"])
            self.assertFalse(call1["can_promote_members"])
            self.assertIn("Default Promote Powers", msg1.answer.await_args.args[0])
            mock_bot.set_chat_administrator_custom_title.assert_not_awaited()

            # 2. Custom per-admin powers for user 555002 + admin tag on reply (/promote GCceo)
            msg2 = make_msg(555002, "Special Admin")
            cmd_reply_tag = MagicMock(args="GCceo")
            asyncio.run(bot.handle_promote(msg2, cmd_reply_tag, mock_bot))
            call2 = mock_bot.promote_chat_member.await_args_list[1].kwargs
            self.assertEqual(call2["user_id"], 555002)
            self.assertFalse(call2["can_delete_messages"])
            self.assertFalse(call2["can_restrict_members"])
            self.assertTrue(call2["can_pin_messages"])
            self.assertTrue(call2["can_manage_video_chats"])
            self.assertTrue(call2["can_change_info"])
            self.assertTrue(call2["can_promote_members"])
            mock_bot.set_chat_administrator_custom_title.assert_awaited_once_with(
                chat_id=chat_id, user_id=555002, custom_title="GCceo"
            )
            self.assertIn("Custom Admin Powers", msg2.answer.await_args.args[0])
            self.assertIn("GCceo", msg2.answer.await_args.args[0])

            # 3. Promote via @username + multi-word tag (>16 chars trimmed safely)
            bot.USERNAME_CACHE["newlead"] = (555003, "New Lead")
            msg3 = make_msg(555003, "New Lead", with_reply=False)
            cmd_uname_tag = MagicMock(args="@newlead Head Moderator Plus")
            asyncio.run(bot.handle_promote(msg3, cmd_uname_tag, mock_bot))
            self.assertEqual(
                mock_bot.set_chat_administrator_custom_title.await_args.kwargs,
                {"chat_id": chat_id, "user_id": 555003, "custom_title": "Head Moderator P"},
            )
            self.assertIn("trimmed to 16 chars", msg3.answer.await_args.args[0])

            # 4. Tag API failure still reports successful promotion cleanly
            mock_bot.set_chat_administrator_custom_title = AsyncMock(
                side_effect=Exception("CHAT_ADMIN_REQUIRED")
            )
            msg4 = make_msg(555004, "Tag Err User")
            asyncio.run(bot.handle_promote(msg4, MagicMock(args="CEO"), mock_bot))
            self.assertIn("Promoted:", msg4.answer.await_args.args[0])
            self.assertIn("Not set", msg4.answer.await_args.args[0])

    def test_promote_powers_access_control_and_callbacks(self):
        """Verify Promote Powers settings are strictly accessible ONLY to Exempt Admins or Add-Admins."""
        import asyncio
        from unittest.mock import AsyncMock, MagicMock, patch
        from aiogram.enums import ChatType

        chat_id = -100333222111
        bot.CHAT_SETTINGS.pop(chat_id, None)
        s = bot.CHAT_SETTINGS[chat_id]
        s["excepted_admins"] = [7001]  # Exempt Admin

        mock_bot = MagicMock()
        mock_bot.get_chat_administrators = AsyncMock(return_value=[])
        mock_bot.get_chat_member = AsyncMock(side_effect=Exception("not needed"))
        mock_bot.promote_chat_member = AsyncMock(return_value=True)

        def make_query(data, uid):
            q = MagicMock()
            q.data = data
            q.from_user = MagicMock(id=uid)
            q.message = MagicMock()
            q.message.chat.type = ChatType.PRIVATE
            q.message.message_id = 42
            q.message.sender_chat = None
            q.message.edit_text = AsyncMock()
            q.answer = AsyncMock()
            return q

        with patch.object(bot, "get_cached_chat_title", new=AsyncMock(return_value="Power Test Group")), \
             patch.object(bot.DatabaseService, "save_settings_background"), \
             patch.object(bot.DatabaseService, "log_moderation_background"):

            # 1. Ordinary admin (NOT exempt, NOT add-admin) -> DENIED on promotepowers
            q_denied = make_query(f"dm:menu:promotepowers:{chat_id}", 7003)
            with patch.object(bot, "check_can_setup_bot", new=AsyncMock(return_value=False)), \
                 patch.object(bot, "check_can_manage_promote_powers", new=AsyncMock(return_value=False)):
                asyncio.run(bot.handle_settings_callback(q_denied, mock_bot))
            q_denied.message.edit_text.assert_not_awaited()
            self.assertTrue(q_denied.answer.await_args.kwargs.get("show_alert"))

            # 2. Add-Admin (can_promote_members=True, NOT exempt) -> ALLOWED on promotepowers & defperm toggle, DENIED on page:2
            q_add_admin_ok = make_query(f"dm:dp:vid:{chat_id}", 7002)
            with patch.object(bot, "check_can_setup_bot", new=AsyncMock(return_value=False)), \
                 patch.object(bot, "check_can_manage_promote_powers", new=AsyncMock(return_value=True)):
                asyncio.run(bot.handle_settings_callback(q_add_admin_ok, mock_bot))
            self.assertTrue(s["default_promote_perms"]["can_manage_video_chats"])
            q_add_admin_ok.message.edit_text.assert_awaited_once()

            q_add_admin_page2 = make_query(f"dm:page:2:{chat_id}", 7002)
            with patch.object(bot, "check_can_setup_bot", new=AsyncMock(return_value=False)), \
                 patch.object(bot, "check_can_manage_promote_powers", new=AsyncMock(return_value=True)):
                asyncio.run(bot.handle_settings_callback(q_add_admin_page2, mock_bot))
            q_add_admin_page2.message.edit_text.assert_not_awaited()

            # 3. Exempt Admin -> ALLOWED on per-admin permission toggle + apply + reset
            q_exempt_ap = make_query(f"dm:ap:ban:{chat_id}:8009", 7001)
            with patch.object(bot, "check_can_setup_bot", new=AsyncMock(return_value=True)):
                asyncio.run(bot.handle_settings_callback(q_exempt_ap, mock_bot))
            self.assertIn("8009", s["admin_custom_perms"])
            # Ban defaulted True, so toggling flipped it to False
            self.assertFalse(s["admin_custom_perms"]["8009"]["perms"]["can_restrict_members"])

            q_exempt_apply = make_query(f"dm:admapply:{chat_id}:8009", 7001)
            with patch.object(bot, "check_can_setup_bot", new=AsyncMock(return_value=True)):
                asyncio.run(bot.handle_settings_callback(q_exempt_apply, mock_bot))
            mock_bot.promote_chat_member.assert_awaited_once()

            q_exempt_del = make_query(f"dm:admdel:{chat_id}:8009", 7001)
            with patch.object(bot, "check_can_setup_bot", new=AsyncMock(return_value=True)):
                asyncio.run(bot.handle_settings_callback(q_exempt_del, mock_bot))
            self.assertNotIn("8009", s["admin_custom_perms"])

        # Verify Page 2 exposes Promote Powers button
        p2_kb = bot.generate_settings_page2_keyboard(chat_id, is_dm=True)
        p2_cbs = [btn.callback_data for row in p2_kb.inline_keyboard for btn in row]
        self.assertIn(f"dm:menu:promotepowers:{chat_id}", p2_cbs)

    def test_check_can_manage_promote_powers_real_logic(self):
        """Verify check_can_manage_promote_powers allows Exempt Admins & Add-Admins only."""
        import asyncio
        from unittest.mock import AsyncMock, MagicMock
        from aiogram.types import ChatMemberAdministrator, ChatMemberMember

        chat_id = -100444555666
        bot.CHAT_SETTINGS.pop(chat_id, None)
        bot.ADMIN_CACHE.clear()
        bot.CHAT_SETTINGS[chat_id]["excepted_admins"] = [101]

        add_admin = MagicMock(spec=ChatMemberAdministrator)
        add_admin.is_anonymous = False
        add_admin.can_restrict_members = False
        add_admin.can_delete_messages = True
        add_admin.can_pin_messages = False
        add_admin.can_promote_members = True
        add_admin.can_change_info = False
        add_admin.can_invite_users = False

        basic_admin = MagicMock(spec=ChatMemberAdministrator)
        basic_admin.is_anonymous = False
        basic_admin.can_restrict_members = True
        basic_admin.can_delete_messages = True
        basic_admin.can_pin_messages = True
        basic_admin.can_promote_members = False
        basic_admin.can_change_info = False
        basic_admin.can_invite_users = False

        plain_member = MagicMock(spec=ChatMemberMember)

        async def fake_get_chat_member(chat_id, user_id):
            if user_id == 102:
                return add_admin
            if user_id == 103:
                return basic_admin
            return plain_member

        mock_bot = MagicMock()
        mock_bot.get_chat_member = AsyncMock(side_effect=fake_get_chat_member)

        async def run_checks():
            exempt_ok = await bot.check_can_manage_promote_powers(mock_bot, chat_id, 101)
            add_adm_ok = await bot.check_can_manage_promote_powers(mock_bot, chat_id, 102)
            basic_adm_ok = await bot.check_can_manage_promote_powers(mock_bot, chat_id, 103)
            member_ok = await bot.check_can_manage_promote_powers(mock_bot, chat_id, 104)
            return exempt_ok, add_adm_ok, basic_adm_ok, member_ok

        exempt_ok, add_adm_ok, basic_adm_ok, member_ok = asyncio.run(run_checks())
        self.assertTrue(exempt_ok)
        self.assertTrue(add_adm_ok)
        self.assertFalse(basic_adm_ok)
        self.assertFalse(member_ok)

    def test_report_mute_and_ban_duration_menus_and_custom(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock
        from aiogram.enums import ChatType
        from aiogram.types import ChatMemberAdministrator, User

        async def _run():
            chat_id = -1001234567890
            target_mid = 987654
            target_uid = 1234567890
            msg_link = f"https://t.me/c/1234567890/{target_mid}"

            # 1. Verify primary & duration keyboards stay within 64-byte Telegram limit
            for prefix in ("rep", "pmrep"):
                main_kb = bot._build_report_keyboard(prefix, chat_id, target_mid, target_uid, msg_link=msg_link, include_dismiss=(prefix == "rep"))
                for kind in ("m", "b"):
                    dur_kb = bot._build_report_duration_keyboard(prefix, kind, chat_id, target_mid, target_uid, msg_link=msg_link)
                    texts = [b.text for r in dur_kb.inline_keyboard for b in r]
                    self.assertTrue(any("15m" in t for t in texts))
                    self.assertTrue(any("1d" in t for t in texts))
                    self.assertTrue(any("Permanent" in t for t in texts))
                    self.assertTrue(any("Custom" in t for t in texts))
                    self.assertTrue(any("Back" in t for t in texts))
                    for row in main_kb.inline_keyboard + dur_kb.inline_keyboard:
                        for btn in row:
                            if btn.callback_data:
                                self.assertLessEqual(len(btn.callback_data.encode("utf-8")), 64)

            bot.ADMIN_CACHE.clear()
            bot.PENDING_CUSTOM_INPUT.clear()
            admin_user = User(id=501, is_bot=False, first_name="ModAdmin")
            adm_member = MagicMock(spec=ChatMemberAdministrator)
            adm_member.is_anonymous = False
            adm_member.can_restrict_members = True
            adm_member.can_delete_messages = True
            adm_member.can_pin_messages = False
            adm_member.can_promote_members = False
            adm_member.can_change_info = False
            adm_member.can_invite_users = False

            mock_bot = MagicMock()
            mock_bot.get_chat_member = AsyncMock(return_value=adm_member)
            mock_bot.restrict_chat_member = AsyncMock()
            mock_bot.ban_chat_member = AsyncMock()
            mock_bot.delete_message = AsyncMock()
            mock_bot.edit_message_text = AsyncMock()
            mock_bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=777))

            main_kb = bot._build_report_keyboard("rep", chat_id, target_mid, target_uid, msg_link=msg_link, include_dismiss=True)

            def _mk_q(data, is_dm=False, markup=main_kb):
                q = MagicMock()
                q.data = data
                q.from_user = admin_user
                q.answer = AsyncMock()
                q.message = MagicMock()
                q.message.chat = SimpleNamespace(id=501 if is_dm else chat_id, type=ChatType.PRIVATE if is_dm else ChatType.SUPERGROUP)
                q.message.sender_chat = None
                q.message.message_id = 333
                q.message.reply_markup = markup
                q.message.edit_reply_markup = AsyncMock()
                q.message.edit_text = AsyncMock()
                return q

            # 2. Tap Mute -> displays duration menu; Back -> restores main menu
            q_mute = _mk_q(f"rep:mute:{chat_id}:{target_mid}:{target_uid}")
            await bot.handle_report_action_callback(q_mute, mock_bot)
            dur_markup = q_mute.message.edit_reply_markup.await_args.kwargs["reply_markup"]
            self.assertTrue(any("1d" in b.text for r in dur_markup.inline_keyboard for b in r))

            q_back = _mk_q(f"rep:back:{chat_id}:{target_mid}:{target_uid}", markup=dur_markup)
            await bot.handle_report_action_callback(q_back, mock_bot)
            restored = q_back.message.edit_reply_markup.await_args.kwargs["reply_markup"]
            self.assertTrue(any(b.url == msg_link for r in restored.inline_keyboard for b in r))

            # 3. Execute Mute 1d (86400s)
            q_m1d = _mk_q(f"rep:md:{chat_id}:{target_mid}:{target_uid}:86400", markup=dur_markup)
            await bot.handle_report_action_callback(q_m1d, mock_bot)
            mock_bot.restrict_chat_member.assert_awaited_once()
            self.assertIsNotNone(mock_bot.restrict_chat_member.await_args.kwargs["until_date"])
            mock_bot.delete_message.assert_awaited_with(chat_id=chat_id, message_id=target_mid)
            self.assertIn("1d", q_m1d.message.edit_text.await_args.args[0])

            # 4. Tap Ban -> Permanent (0)
            q_ban_menu = _mk_q(f"pmrep:ban:{chat_id}:{target_mid}:{target_uid}", is_dm=True)
            await bot.handle_pm_report_action_callback(q_ban_menu, mock_bot)
            ban_dur_markup = q_ban_menu.message.edit_reply_markup.await_args.kwargs["reply_markup"]
            self.assertTrue(any("Permanent" in b.text for r in ban_dur_markup.inline_keyboard for b in r))

            q_bperm = _mk_q(f"pmrep:bd:{chat_id}:{target_mid}:{target_uid}:0", is_dm=True, markup=ban_dur_markup)
            await bot.handle_pm_report_action_callback(q_bperm, mock_bot)
            mock_bot.ban_chat_member.assert_awaited_once()
            self.assertIsNone(mock_bot.ban_chat_member.await_args.kwargs["until_date"])
            self.assertIn("Permanent", q_bperm.message.edit_text.await_args.args[0])

            # 5. Custom Ban Duration via DM input (2h = 7200s)
            mock_bot.ban_chat_member.reset_mock()
            q_bcust = _mk_q(f"pmrep:bd:{chat_id}:{target_mid}:{target_uid}:cust", is_dm=True, markup=ban_dur_markup)
            await bot.handle_pm_report_action_callback(q_bcust, mock_bot)
            self.assertIn(501, bot.PENDING_CUSTOM_INPUT)

            dm_dur_msg = MagicMock()
            dm_dur_msg.chat = SimpleNamespace(id=501, type=ChatType.PRIVATE)
            dm_dur_msg.from_user = admin_user
            dm_dur_msg.text = "2h"
            dm_dur_msg.delete = AsyncMock()
            await bot.handle_dm_custom_text(dm_dur_msg, mock_bot)
            mock_bot.ban_chat_member.assert_awaited_once()
            self.assertIsNotNone(mock_bot.ban_chat_member.await_args.kwargs["until_date"])
            mock_bot.edit_message_text.assert_awaited_once()

        asyncio.run(_run())

    def test_inactive_group_5day_autoleave_and_full_purge(self):
        import asyncio
        import time
        from unittest.mock import AsyncMock, MagicMock, patch
        from database import DatabaseService, MongoDBManager

        async def _run():
            bot.CHAT_SETTINGS.clear()
            bot.CHAT_TITLES.clear()
            bot.LAST_GROUP_ACTIVITY_TS.clear()
            bot.ACCEPTED_MEMBERS_CACHE.clear()
            bot.WARN_CACHE.clear()
            bot.AUTHORIZED_ADMINS_CACHE.clear()
            bot.PROFILE_EXEMPTIONS_CACHE.clear()
            bot.MESSAGE_SCHEDULER.clear_runtime_state()

            stale_cid = -100901001
            active_cid = -100902002
            now_ts = time.time()
            six_days_ago = now_ts - (5 * 86400 + 60)
            two_days_ago = now_ts - (2 * 86400)

            _ = bot.CHAT_SETTINGS[stale_cid]
            bot.CHAT_TITLES[stale_cid] = "Dead Group"
            bot.LAST_GROUP_ACTIVITY_TS[stale_cid] = six_days_ago
            bot.WARN_CACHE[stale_cid][701] = 2

            _ = bot.CHAT_SETTINGS[active_cid]
            bot.CHAT_TITLES[active_cid] = "Active Group"
            bot.LAST_GROUP_ACTIVITY_TS[active_cid] = two_days_ago

            # Member 701 only in Dead Group -> should be pruned; Member 702 in both -> stays with Active Group only
            bot.ACCEPTED_MEMBERS_CACHE[701] = {"user_id": 701, "chat_ids": [stale_cid], "chat_titles": ["Dead Group"]}
            bot.ACCEPTED_MEMBERS_CACHE[702] = {"user_id": 702, "chat_ids": [stale_cid, active_cid], "chat_titles": ["Dead Group", "Active Group"]}

            with patch.object(DatabaseService, "upsert_message_schedule", new=AsyncMock(return_value=True)), \
                 patch.object(DatabaseService, "delete_message_schedule", new=AsyncMock(return_value=True)), \
                 patch.object(DatabaseService, "upsert_schedule_state_background", new=MagicMock()), \
                 patch.object(DatabaseService, "purge_group_data", new=AsyncMock(return_value={"chat_settings": 1})) as mock_purge_db, \
                 patch.object(MongoDBManager, "is_connected", return_value=True), \
                 patch.object(bot.MENTION_SCHEDULER, "delete_schedule", new=AsyncMock()), \
                 patch.object(bot.MENTION_MANAGER, "cancel_operation", new=AsyncMock()):

                await bot.MESSAGE_SCHEDULER.create_schedule({
                    "name": "Dead Local",
                    "scope": "GROUP",
                    "chat_id": stale_cid,
                    "message": {"msg_type": "text", "text": "Hi"},
                })

                mock_bot = MagicMock()
                mock_bot.id = 999
                mock_bot.leave_chat = AsyncMock(return_value=True)
                mock_bot.get_chat_member = AsyncMock(side_effect=Exception("skip"))

                left = await bot.sweep_inactive_groups(mock_bot, now_ts=now_ts)
                self.assertEqual(left, [stale_cid])
                mock_bot.leave_chat.assert_awaited_once_with(chat_id=stale_cid)
                mock_purge_db.assert_awaited_once_with(stale_cid, chat_title="Dead Group")

                # Stale group & its local schedule & solo member vanish everywhere; Active group untouched
                self.assertNotIn(stale_cid, bot.CHAT_SETTINGS)
                self.assertNotIn(stale_cid, bot.WARN_CACHE)
                self.assertEqual(bot.MESSAGE_SCHEDULER.list_local_schedules(stale_cid), [])
                self.assertNotIn(701, bot.ACCEPTED_MEMBERS_CACHE)
                self.assertEqual(bot.ACCEPTED_MEMBERS_CACHE[702]["chat_ids"], [active_cid])
                self.assertEqual(bot.ACCEPTED_MEMBERS_CACHE[702]["chat_titles"], ["Active Group"])
                self.assertIn(active_cid, bot.CHAT_SETTINGS)

                # Dashboard groups snapshot excludes dead group
                snap = await bot.get_scheduler_groups_snapshot(mock_bot)
                self.assertEqual([g["chat_id"] for g in snap], [active_cid])

                # Real incoming message resets 5-day clock for active_cid
                bot._record_group_activity(active_cid, "Active Group", now_epoch=now_ts)
                self.assertAlmostEqual(bot.LAST_GROUP_ACTIVITY_TS[active_cid], now_ts, places=1)

        asyncio.run(_run())

    def test_admins_mention_commands_skip_options_and_dm_access(self):
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock, patch
        from aiogram.enums import ChatType
        from aiogram.types import ChatMemberAdministrator, ChatMemberMember, ChatMemberOwner, User

        async def _run():
            chat_id = -100777999
            bot.ADMIN_CACHE.clear()
            bot.AUTHORIZED_ADMINS_CACHE.clear()
            bot.CHAT_SETTINGS[chat_id] = bot.DEFAULT_CHAT_CONFIG.copy()
            bot.CHAT_TITLES[chat_id] = "Admin Call Group"

            u_owner = User(id=101, is_bot=False, first_name="OwnerOne", username="owner_u")
            u_anon = User(id=102, is_bot=False, first_name="AnonAdmin", username=None)
            u_reg = User(id=103, is_bot=False, first_name="RegAdmin", username="reg_adm")
            u_bot = User(id=104, is_bot=True, first_name="HelperBot", username="helper_bot")
            u_mem = User(id=200, is_bot=False, first_name="RegularMember")

            adm_owner = ChatMemberOwner(user=u_owner, is_anonymous=False)
            adm_anon = MagicMock(spec=ChatMemberAdministrator, user=u_anon, is_anonymous=True)
            adm_reg = MagicMock(spec=ChatMemberAdministrator, user=u_reg, is_anonymous=False)
            adm_bot = MagicMock(spec=ChatMemberAdministrator, user=u_bot, is_anonymous=False)

            mock_bot = MagicMock()
            mock_bot.id = 999
            mock_bot.get_chat_administrators = AsyncMock(return_value=[adm_owner, adm_anon, adm_reg, adm_bot])
            mock_bot.send_message = AsyncMock(return_value=SimpleNamespace(message_id=555))

            async def _gcm(chat_id, user_id):
                if user_id == 101:
                    return adm_owner
                if user_id == 102:
                    return adm_anon
                if user_id == 103:
                    return adm_reg
                return ChatMemberMember(user=u_mem)

            mock_bot.get_chat_member = AsyncMock(side_effect=_gcm)

            # 1. Default -> /admins, @admin, @admins include Owner, Anonymous Admin & Regular Admins (never bots)
            msg = MagicMock()
            msg.chat = SimpleNamespace(id=chat_id, type=ChatType.SUPERGROUP, title="Admin Call Group")
            msg.from_user = u_mem
            msg.message_id = 300
            msg.reply_to_message = SimpleNamespace(message_id=299, from_user=u_mem)
            msg.message_thread_id = None
            msg.link = None
            msg.text = "@admins please help"
            msg.caption = None

            with patch.object(bot.DatabaseService, "save_settings_background", new=MagicMock()):
                mentioned = await bot.trigger_admins_mention(mock_bot, msg, reason="@admins please help")
                self.assertEqual(set(mentioned), {101, 102, 103})
                sent_txt = mock_bot.send_message.await_args.kwargs["text"]
                self.assertIn("tg://user?id=101", sent_txt)
                self.assertIn("tg://user?id=102", sent_txt)
                self.assertIn("tg://user?id=103", sent_txt)
                self.assertEqual(mock_bot.send_message.await_args.kwargs["reply_to_message_id"], 299)

                # 2. Skip Anonymous Admin ON -> excludes 102, keeps Owner & Regular Admin
                bot.CHAT_SETTINGS[chat_id]["admins_skip_anonymous"] = True
                mentioned_no_anon = await bot.trigger_admins_mention(mock_bot, msg, reason="@admin")
                self.assertEqual(set(mentioned_no_anon), {101, 103})

                # 3. Skip Owner ON & Skip Anonymous OFF -> excludes 101, keeps Anonymous & Regular Admin
                bot.CHAT_SETTINGS[chat_id]["admins_skip_anonymous"] = False
                bot.CHAT_SETTINGS[chat_id]["admins_skip_owner"] = True
                mentioned_no_owner = await bot.trigger_admins_mention(mock_bot, msg, reason="")
                self.assertEqual(set(mentioned_no_owner), {102, 103})

                # 4. /admins command handler invocation works cleanly
                cmd_msg = MagicMock()
                cmd_msg.chat = SimpleNamespace(id=chat_id, type=ChatType.SUPERGROUP, title="Admin Call Group")
                cmd_msg.from_user = u_mem
                cmd_msg.message_id = 301
                cmd_msg.reply_to_message = None
                cmd_msg.message_thread_id = None
                cmd_msg.link = None
                await bot.handle_admins_command(cmd_msg, SimpleNamespace(args="urgent"), mock_bot)
                self.assertIn("tg://user?id=102", mock_bot.send_message.await_args.kwargs["text"])

                # 5. DM Settings access: Authorized Admin, Owner, Anonymous Admin allowed; unauthorized regular admin/member denied
                bot.AUTHORIZED_ADMINS_CACHE[chat_id][103] = {"chat_id": chat_id, "user_id": 103, "can_delegate": False}
                q_auth = MagicMock(
                    data=f"dm:toggle:admins_skip_owner:{chat_id}:admincall",
                    from_user=u_reg,
                    answer=AsyncMock(),
                    message=MagicMock(chat=SimpleNamespace(id=103, type=ChatType.PRIVATE), sender_chat=None, message_id=9, edit_text=AsyncMock()),
                )
                prev_val = bot.CHAT_SETTINGS[chat_id]["admins_skip_owner"]
                await bot.handle_settings_callback(q_auth, mock_bot)
                self.assertEqual(bot.CHAT_SETTINGS[chat_id]["admins_skip_owner"], not prev_val)

                # Personal anonymous admin in DM also allowed
                q_anon_dm = MagicMock(
                    data=f"dm:toggle:admins_skip_anonymous:{chat_id}:admincall",
                    from_user=u_anon,
                    answer=AsyncMock(),
                    message=MagicMock(chat=SimpleNamespace(id=102, type=ChatType.PRIVATE), sender_chat=None, message_id=10, edit_text=AsyncMock()),
                )
                await bot.handle_settings_callback(q_anon_dm, mock_bot)
                self.assertTrue(bot.CHAT_SETTINGS[chat_id]["admins_skip_anonymous"])

                # Regular member denied from changing DM settings
                q_mem = MagicMock(
                    data=f"dm:toggle:admins_skip_owner:{chat_id}:admincall",
                    from_user=u_mem,
                    answer=AsyncMock(),
                    message=MagicMock(chat=SimpleNamespace(id=200, type=ChatType.PRIVATE), sender_chat=None, message_id=11, edit_text=AsyncMock()),
                )
                await bot.handle_settings_callback(q_mem, mock_bot)
                self.assertTrue(q_mem.answer.await_args.kwargs.get("show_alert"))

        asyncio.run(_run())

    def test_inline_bot_blocklist_and_delinline_exempts_owner_and_anon_only(self):
        """Verify /addblocklist inline:@Bot, /removeblocklist inline, and /delinline block members & admins while exempting Owner & Anonymous Admin."""
        import asyncio
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, MagicMock, patch
        from aiogram.enums import ChatType
        from database.models import ChatSettingsModel

        async def _run():
            chat_id = -100991122334
            bot.CHAT_SETTINGS.pop(chat_id, None)
            bot.CHAT_TITLES[chat_id] = "Inline Guard Group"

            mock_bot = MagicMock()
            mock_bot.id = 888000
            mock_bot.delete_message = AsyncMock()
            mock_bot.send_message = AsyncMock()

            def make_cmd_msg(uid=101, sender_chat=None):
                m = MagicMock()
                m.chat = SimpleNamespace(id=chat_id, type=ChatType.SUPERGROUP, title="Inline Guard Group")
                m.from_user = SimpleNamespace(id=uid, full_name=f"User {uid}", username=f"u{uid}", is_bot=False)
                m.sender_chat = sender_chat
                m.reply_to_message = None
                m.delete = AsyncMock()
                m.answer = AsyncMock()
                m.reply = AsyncMock()
                return m

            def make_inline_msg(uid, via_uname="PsstRobot", via_id=77711, sender_chat=None):
                m = MagicMock()
                m.chat = SimpleNamespace(id=chat_id, type=ChatType.SUPERGROUP, title="Inline Guard Group")
                m.from_user = SimpleNamespace(id=uid, full_name=f"User {uid}", username=f"u{uid}", is_bot=(uid == 1087968824))
                m.sender_chat = sender_chat
                m.reply_to_message = None
                m.via_bot = SimpleNamespace(id=via_id, is_bot=True, username=via_uname)
                m.text = "Inline result"
                m.caption = None
                m.entities = []
                m.caption_entities = []
                m.forward_origin = None
                m.forward_from = None
                m.forward_from_chat = None
                m.quote = None
                m.sticker = m.photo = m.video = m.animation = m.document = m.voice = m.audio = None
                m.delete = AsyncMock()
                return m

            async def _fake_role(b, cid, uid, sender_chat_id=None, is_dm=False):
                if uid == 101:
                    return "owner", {"is_admin", "owner"}, False
                if sender_chat_id == chat_id and uid == 1087968824:
                    return "anon_admin", {"is_admin", "is_anonymous"}, True
                if uid in (102, 103):
                    return "tg_admin", {"is_admin", "can_delete_messages"}, False
                return "member", set(), False

            # User 103 is an explicitly Authorized Admin (/addadmin); User 102 is an ordinary admin only
            bot.AUTHORIZED_ADMINS_CACHE[chat_id][103] = {"chat_id": chat_id, "user_id": 103, "can_delegate": False}

            with patch.object(bot, "check_can_setup_bot", new=AsyncMock(return_value=True)), \
                 patch.object(bot, "check_admin_rights", new=AsyncMock(side_effect=lambda b, c, u, **k: u in (101, 102, 103, 1087968824))), \
                 patch.object(bot.AUTH_SERVICE, "get_telegram_role", new=AsyncMock(side_effect=_fake_role)), \
                 patch.object(bot.DatabaseService, "save_settings_background"), \
                 patch.object(bot.PROFILE_INSPECTOR, "get_profile", new=AsyncMock(return_value=bot.ProfileSnapshot(user_id=200, bio_available=False, channel_available=False))):

                # 1. /addblocklist inline:@PsstRobot
                await bot.handle_addblocklist(make_cmd_msg(101), SimpleNamespace(args="inline:@PsstRobot"), mock_bot)
                self.assertEqual(bot.CHAT_SETTINGS[chat_id]["inline_bot_blocklist"], ["psstrobot"])

                # Regular member using @PsstRobot -> DELETED
                m_mem = make_inline_msg(200, "PsstRobot")
                await bot.message_media_and_link_interceptor(m_mem, mock_bot)
                m_mem.delete.assert_awaited_once()

                # Ordinary non-authorized admin (102) using @PsstRobot -> ALSO DELETED!
                m_adm = make_inline_msg(102, "psstrobot")
                await bot.message_media_and_link_interceptor(m_adm, mock_bot)
                m_adm.delete.assert_awaited_once()

                # Authorized Admin (103, /addadmin) using @PsstRobot -> EXEMPT!
                m_auth = make_inline_msg(103, "PsstRobot")
                await bot.message_media_and_link_interceptor(m_auth, mock_bot)
                m_auth.delete.assert_not_awaited()

                # Group Owner (101) using @PsstRobot -> EXEMPT!
                m_own = make_inline_msg(101, "PsstRobot")
                await bot.message_media_and_link_interceptor(m_own, mock_bot)
                m_own.delete.assert_not_awaited()

                # Anonymous Admin using @PsstRobot -> EXEMPT!
                m_anon = make_inline_msg(1087968824, "PsstRobot", sender_chat=SimpleNamespace(id=chat_id))
                await bot.message_media_and_link_interceptor(m_anon, mock_bot)
                m_anon.delete.assert_not_awaited()

                # Other inline bot (@gif) allowed while only @PsstRobot is blocked
                m_other = make_inline_msg(200, "gif", via_id=77722)
                await bot.message_media_and_link_interceptor(m_other, mock_bot)
                m_other.delete.assert_not_awaited()

                # 2. /delinline toggles ON auto-delete for ALL inline bots
                await bot.handle_delinline(make_cmd_msg(101), SimpleNamespace(args="on"), mock_bot)
                self.assertTrue(bot.CHAT_SETTINGS[chat_id]["auto_delete_inline_bots"])

                m_gif_mem = make_inline_msg(200, "gif", via_id=77722)
                m_gif_adm = make_inline_msg(102, "gif", via_id=77722)
                m_gif_auth = make_inline_msg(103, "gif", via_id=77722)
                m_gif_own = make_inline_msg(101, "gif", via_id=77722)
                await bot.message_media_and_link_interceptor(m_gif_mem, mock_bot)
                await bot.message_media_and_link_interceptor(m_gif_adm, mock_bot)
                await bot.message_media_and_link_interceptor(m_gif_auth, mock_bot)
                await bot.message_media_and_link_interceptor(m_gif_own, mock_bot)
                m_gif_mem.delete.assert_awaited_once()
                m_gif_adm.delete.assert_awaited_once()
                m_gif_auth.delete.assert_not_awaited()
                m_gif_own.delete.assert_not_awaited()

                # 3. /removeblocklist inline clears entire inline blocklist & auto-delete
                await bot.handle_removeblocklist(make_cmd_msg(101), SimpleNamespace(args="inline"), mock_bot)
                self.assertEqual(bot.CHAT_SETTINGS[chat_id]["inline_bot_blocklist"], [])
                self.assertFalse(bot.CHAT_SETTINGS[chat_id]["auto_delete_inline_bots"])

                # 4. DM Settings UI setup (Blocks -> Add, Toggle, Remove, Clear) + Strict Auth Enforcement
                bot.CHAT_SETTINGS[chat_id]["excepted_admins"] = [104]  # Legacy exempted admin (NOT /addadmin)
                bot.CHAT_SETTINGS[chat_id]["inline_bot_blocklist"] = []
                bot.CHAT_SETTINGS[chat_id]["auto_delete_inline_bots"] = False

                with patch.object(bot, "send_or_replace_dm_settings", new=AsyncMock()) as dm_mock:
                    # Page 1 DM Settings exposes 🤖 Inline Bots button directly
                    p1_kb = bot.generate_settings_page1_keyboard(chat_id, is_dm=True)
                    p1_cbs = [b.callback_data for r in p1_kb.inline_keyboard for b in r]
                    self.assertIn(f"dm:menu:inlinebl:{chat_id}", p1_cbs)

                    # Authorized Admin (103) opens inlinebl submenu & toggles 🌐 All (Inline & Whisper Bots)
                    q_tog_all = MagicMock(
                        data=f"dm:toggle:auto_delete_inline_bots:{chat_id}:inlinebl",
                        from_user=SimpleNamespace(id=103, full_name="AuthAdmin", username="authadm"),
                        answer=AsyncMock(),
                        message=MagicMock(chat=SimpleNamespace(id=103, type=ChatType.PRIVATE), sender_chat=None, message_id=19, edit_text=AsyncMock()),
                    )
                    await bot.handle_settings_callback(q_tog_all, mock_bot)
                    self.assertTrue(bot.CHAT_SETTINGS[chat_id]["auto_delete_inline_bots"])
                    bot.CHAT_SETTINGS[chat_id]["auto_delete_inline_bots"] = False

                    # Authorized Admin (103) opens cust:inlbladd & adds @PsstRobot + @vid via DM
                    q_add_auth = MagicMock(
                        data=f"dm:cust:inlbladd:{chat_id}",
                        from_user=SimpleNamespace(id=103, full_name="AuthAdmin", username="authadm"),
                        answer=AsyncMock(),
                        message=MagicMock(chat=SimpleNamespace(id=103, type=ChatType.PRIVATE), sender_chat=None, message_id=20, edit_text=AsyncMock()),
                    )
                    await bot.handle_settings_callback(q_add_auth, mock_bot)
                    self.assertEqual(bot.PENDING_CUSTOM_INPUT.get(103), (chat_id, "inlbladd"))

                    dm_in = MagicMock()
                    dm_in.from_user = SimpleNamespace(id=103, full_name="AuthAdmin", username="authadm")
                    dm_in.chat = SimpleNamespace(id=103, type=ChatType.PRIVATE)
                    dm_in.text = "@PsstRobot, @vid"
                    await bot.handle_dm_custom_text(dm_in, mock_bot)
                    self.assertEqual(bot.CHAT_SETTINGS[chat_id]["inline_bot_blocklist"], ["psstrobot", "vid"])
                    kb_blocks = dm_mock.await_args.kwargs["reply_markup"]
                    blk_btn_texts = [b.text for r in kb_blocks.inline_keyboard for b in r]
                    self.assertIn("🌐 All (Inline & Whisper Bots): ⚪ OFF", blk_btn_texts)
                    self.assertIn("➕ Add Inline Bot", blk_btn_texts)
                    self.assertIn("❌ @psstrobot", blk_btn_texts)
                    self.assertIn("🧹 Clear Inline List", blk_btn_texts)

                    # Quick-remove index 0 via DM callback removes @psstrobot cleanly
                    q_rem_auth = MagicMock(
                        data=f"dm:inlblrem:{chat_id}:0",
                        from_user=SimpleNamespace(id=103, full_name="AuthAdmin", username="authadm"),
                        answer=AsyncMock(),
                        message=MagicMock(chat=SimpleNamespace(id=103, type=ChatType.PRIVATE), sender_chat=None, message_id=20, edit_text=AsyncMock()),
                    )
                    await bot.handle_settings_callback(q_rem_auth, mock_bot)
                    self.assertEqual(bot.CHAT_SETTINGS[chat_id]["inline_bot_blocklist"], ["vid"])

                    # Legacy excepted_admin (104) & ordinary admin (102) DENIED from DM inline blocklist controls & commands
                    for denied_uid in (102, 104, 200):
                        q_den = MagicMock(
                            data=f"dm:toggle:auto_delete_inline_bots:{chat_id}:blocks",
                            from_user=SimpleNamespace(id=denied_uid, full_name="Denied", username="den"),
                            answer=AsyncMock(),
                            message=MagicMock(chat=SimpleNamespace(id=denied_uid, type=ChatType.PRIVATE), sender_chat=None, message_id=21, edit_text=AsyncMock()),
                        )
                        await bot.handle_settings_callback(q_den, mock_bot)
                        self.assertFalse(bot.CHAT_SETTINGS[chat_id]["auto_delete_inline_bots"])
                        self.assertTrue(q_den.answer.await_args.kwargs.get("show_alert"))

                        cmd_den = make_cmd_msg(denied_uid)
                        await bot.handle_addblocklist(cmd_den, SimpleNamespace(args="inline:@BadBot"), mock_bot)
                        self.assertNotIn("badbot", bot.CHAT_SETTINGS[chat_id]["inline_bot_blocklist"])

                # 5. Persistence round-trip preserves new fields
                bot.CHAT_SETTINGS[chat_id]["inline_bot_blocklist"] = ["psstrobot"]
                bot.CHAT_SETTINGS[chat_id]["auto_delete_inline_bots"] = True
                restored = ChatSettingsModel.from_in_memory_dict(chat_id, "Inline Guard Group", bot.CHAT_SETTINGS[chat_id]).to_in_memory_dict()
                self.assertEqual(restored["inline_bot_blocklist"], ["psstrobot"])
                self.assertTrue(restored["auto_delete_inline_bots"])

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main()
