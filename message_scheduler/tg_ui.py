"""
Telegram Inline UI & Draft Composer for Local Group Message Schedules.
Strictly scoped to LOCAL (GROUP) schedules only; GLOBAL schedules are never exposed,
listed, editable, or deletable through Telegram menus or callbacks.
"""

from __future__ import annotations

import asyncio
import copy
import html
import re
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from aiogram import Bot
from aiogram.enums import ChatType, ParseMode
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .engine import MessageSchedulerEngine, _ensure_utc
from .models import (
    BUTTON_STYLES,
    MessageScheduleModel,
    build_aiogram_keyboard,
    format_duration_compact,
    normalize_keywords,
    parse_duration_seconds,
    parse_random_duration_range,
    sanitize_schedule_for_group_admin,
    validate_button_url,
)

# Drafts keyed by (user_id, chat_id) -> mutable draft schedule dict
SCHED_DRAFTS: Dict[Tuple[int, int], Dict[str, Any]] = {}
_ALBUM_DEBOUNCE_TASKS: Dict[Tuple[int, int, str], asyncio.Task] = {}


def _new_draft(chat_id: int, creator_id: int) -> Dict[str, Any]:
    return {
        "_editing_id": None,
        "name": "Scheduled Message",
        "scope": "GROUP",
        "chat_id": int(chat_id),
        "message": {
            "msg_type": "text",
            "text": "",
            "caption": "",
            "media_file_id": None,
            "media_url": None,
            "media_items": [],
            "buttons": [],
            "separate_buttons_for_album": True,
            "disable_web_page_preview": False,
        },
        "delete_previous": False,
        "auto_reply": False,
        "pin_message": False,
        "delete_pin_notif": False,
        "duration_enabled": True,
        "duration_mode": "FIXED",
        "fixed_seconds": 60,
        "min_seconds": 10,
        "max_seconds": 120,
        "keywords_enabled": False,
        "keywords": [],
        "keyword_match_mode": "contains",
        "keyword_cooldown_sec": 5,
        "active": True,
        "creator_id": int(creator_id),
    }


def _get_or_init_draft(user_id: int, chat_id: int) -> Dict[str, Any]:
    key = (int(user_id), int(chat_id))
    if key not in SCHED_DRAFTS:
        if len(SCHED_DRAFTS) >= 1000:
            for old_k in list(SCHED_DRAFTS.keys())[:250]:
                SCHED_DRAFTS.pop(old_k, None)
        SCHED_DRAFTS[key] = _new_draft(chat_id, user_id)
    return SCHED_DRAFTS[key]


def _fmt_ts(dt: Any) -> str:
    d = _ensure_utc(dt)
    if not d:
        return "—"
    return d.strftime("%Y-%m-%d %H:%M:%S UTC")


def _draft_msg_summary(draft: Dict[str, Any]) -> str:
    m = draft.get("message") or {}
    t = m.get("msg_type", "text")
    raw = (m.get("text") or m.get("caption") or "").strip()
    if raw:
        plain = re.sub(r"<[^>]+>", "", raw)
        plain = re.sub(r"\s+", " ", plain)
        prev = plain[:36] + ("..." if len(plain) > 36 else "")
        return f"{t}: {prev}" if t != "text" else prev
    if t == "media_group":
        return f"Album ({len(m.get('media_items') or [])} items)"
    if t != "text" and (m.get("media_file_id") or m.get("media_url")):
        return f"[{t.title()}]"
    return "Not set"


# ------------------------------------------------------------------
# Menu Renderers
# ------------------------------------------------------------------
def format_schedmenu_text(chat_title: str, engine: MessageSchedulerEngine, chat_id: int) -> str:
    local_list = engine.list_local_schedules(chat_id)
    active_cnt = sum(1 for x in local_list if x.get("active"))
    paused_cnt = len(local_list) - active_cnt
    return (
        f"<b>Manager — {html.escape(chat_title)}</b>\n"
        "📅 <b>Message Scheduler</b>\n"
        "Create and manage automated duration-based and keyword-triggered schedules for this group.\n\n"
        f"• <b>Active Schedules:</b> <code>{active_cnt}</code>\n"
        f"• <b>Paused Schedules:</b> <code>{paused_cnt}</code>"
    )


def generate_schedmenu_keyboard(chat_id: int, is_dm: bool = False) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Create Schedule", callback_data=f"ms:new:{chat_id}")],
        [InlineKeyboardButton(text="📋 Manage Schedules", callback_data=f"ms:list:{chat_id}:0")],
        [InlineKeyboardButton(text="🗑️ Delete Schedule", callback_data=f"ms:delmenu:{chat_id}:0")],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"{prefix}page:2:{chat_id}")],
    ])


def format_schededit_text(chat_title: str, draft: Dict[str, Any]) -> str:
    is_edit = bool(draft.get("_editing_id"))
    title = "✏️ Edit Schedule" if is_edit else "➕ Create Schedule"
    dur_lbl = (
        f"ON ({'Random ' + format_duration_compact(draft['min_seconds']) + '–' + format_duration_compact(draft['max_seconds']) if draft.get('duration_mode') == 'RANDOM' else 'Fixed ' + format_duration_compact(draft.get('fixed_seconds', 60))})"
        if draft.get("duration_enabled") else "OFF"
    )
    kw_list = draft.get("keywords") or []
    kw_lbl = f"ON ({len(kw_list)} kw, {draft.get('keyword_match_mode', 'contains')})" if draft.get("keywords_enabled") else "OFF"
    btn_cnt = sum(len(r) for r in (draft.get("message", {}).get("buttons") or []))
    link_prev_on = not bool(draft.get("message", {}).get("disable_web_page_preview", False))
    return (
        f"<b>Manager — {html.escape(chat_title)}</b>\n"
        f"<b>{title}</b>\n\n"
        f"• <b>Name:</b> <code>{html.escape(draft.get('name', 'Scheduled Message'))}</code>\n"
        f"• <b>Message:</b> <i>{html.escape(_draft_msg_summary(draft))}</i>\n"
        f"• <b>Buttons:</b> <code>{btn_cnt}</code>\n"
        f"• <b>Link Bubble:</b> {'🟢 ON' if link_prev_on else '⚪ OFF'}\n"
        f"• <b>Delete Previous:</b> {'🟢 ON' if draft.get('delete_previous') else '⚪ OFF'}\n"
        f"• <b>Duration:</b> <code>{dur_lbl}</code>\n"
        f"• <b>Auto Reply:</b> {'🟢 ON' if draft.get('auto_reply') else '⚪ OFF'}\n"
        f"• <b>Pin Message:</b> {'🟢 ON' if draft.get('pin_message') else '⚪ OFF'}\n"
        f"• <b>Del Pin Notif:</b> {'🟢 ON' if draft.get('delete_pin_notif') else '⚪ OFF'}\n"
        f"• <b>Target Keywords:</b> <code>{kw_lbl}</code>"
    )


def generate_schededit_keyboard(chat_id: int, draft: Dict[str, Any]) -> InlineKeyboardMarkup:
    del_lbl = "🟢 ON" if draft.get("delete_previous") else "⚪ OFF"
    dur_lbl = "🟢 ON" if draft.get("duration_enabled") else "⚪ OFF"
    rep_lbl = "🟢 ON" if draft.get("auto_reply") else "⚪ OFF"
    pin_lbl = "🟢 ON" if draft.get("pin_message") else "⚪ OFF"
    dp_lbl = "🟢 ON" if draft.get("delete_pin_notif") else "⚪ OFF"
    kw_lbl = "🟢 ON" if draft.get("keywords_enabled") else "⚪ OFF"
    lp_lbl = "🟢 ON" if not bool(draft.get("message", {}).get("disable_web_page_preview", False)) else "⚪ OFF"
    btn_cnt = sum(len(r) for r in (draft.get("message", {}).get("buttons") or []))
    save_lbl = "✅ Save Changes" if draft.get("_editing_id") else "✅ Save & Activate"
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=f"🏷️ Name: {str(draft.get('name', ''))[:14]}", callback_data=f"ms:dset:{chat_id}:name"),
            InlineKeyboardButton(text="💬 Set Message", callback_data=f"ms:dset:{chat_id}:msg"),
        ],
        [
            InlineKeyboardButton(text=f"🔘 Buttons ({btn_cnt})", callback_data=f"ms:btns:{chat_id}"),
            InlineKeyboardButton(text=f"🔗 Link Bubble: {lp_lbl}", callback_data=f"ms:dtog:{chat_id}:linkprev"),
        ],
        [
            InlineKeyboardButton(text=f"🗑️ Del Prev: {del_lbl}", callback_data=f"ms:dtog:{chat_id}:delprev"),
            InlineKeyboardButton(text=f"↩️ Auto Reply: {rep_lbl}", callback_data=f"ms:dtog:{chat_id}:reply"),
        ],
        [
            InlineKeyboardButton(text=f"⏱️ Duration: {dur_lbl}", callback_data=f"ms:dtog:{chat_id}:dur"),
            InlineKeyboardButton(text="⚙️ Config Duration", callback_data=f"ms:durcfg:{chat_id}"),
        ],
        [
            InlineKeyboardButton(text=f"🔑 Keywords: {kw_lbl}", callback_data=f"ms:dtog:{chat_id}:kw"),
            InlineKeyboardButton(text="📝 Config Keywords", callback_data=f"ms:kwcfg:{chat_id}"),
        ],
        [
            InlineKeyboardButton(text=f"📌 Pin: {pin_lbl}", callback_data=f"ms:dtog:{chat_id}:pin"),
            InlineKeyboardButton(text=f"🧹 Del Pin Notif: {dp_lbl}", callback_data=f"ms:dtog:{chat_id}:delpin"),
        ],
        [
            InlineKeyboardButton(text="👁️ Preview Message", callback_data=f"ms:prev:{chat_id}"),
        ],
        [
            InlineKeyboardButton(text=save_lbl, callback_data=f"ms:save:{chat_id}"),
            InlineKeyboardButton(text="❌ Cancel", callback_data=f"ms:cancel:{chat_id}"),
        ],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"ms:menu:{chat_id}")],
    ])


def format_durcfg_text(chat_title: str, draft: Dict[str, Any], state: Optional[Dict[str, Any]] = None) -> str:
    on_s = "🟢 ON" if draft.get("duration_enabled") else "⚪ OFF"
    mode = draft.get("duration_mode", "FIXED")
    fixed_s = format_duration_compact(int(draft.get("fixed_seconds", 60) or 60))
    min_s = format_duration_compact(int(draft.get("min_seconds", 10) or 10))
    max_s = format_duration_compact(int(draft.get("max_seconds", 120) or 120))
    last_ex = _fmt_ts(state.get("last_execution_at")) if state else "—"
    next_ex = _fmt_ts(state.get("next_execution_at")) if state else "—"
    return (
        f"<b>Manager — {html.escape(chat_title)}</b>\n"
        "⏱️ <b>Duration Scheduling Controls</b>\n\n"
        f"• <b>Duration:</b> {on_s}\n"
        f"• <b>Mode:</b> <code>{mode}</code>\n"
        f"• <b>Fixed Interval:</b> <code>{fixed_s}</code>\n"
        f"• <b>Random Min / Max:</b> <code>{min_s}</code> – <code>{max_s}</code>\n"
        f"• <b>Last Execution:</b> <code>{last_ex}</code>\n"
        f"• <b>Next Execution:</b> <code>{next_ex}</code>"
    )


def generate_durcfg_keyboard(chat_id: int, draft: Dict[str, Any]) -> InlineKeyboardMarkup:
    on_s = "🟢 ON" if draft.get("duration_enabled") else "⚪ OFF"
    mode = draft.get("duration_mode", "FIXED")
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=f"⏱️ Duration: {on_s}", callback_data=f"ms:dtog:{chat_id}:dur"),
            InlineKeyboardButton(text=f"🔁 Mode: {mode}", callback_data=f"ms:dtog:{chat_id}:durmode"),
        ],
        [
            InlineKeyboardButton(text="1m", callback_data=f"ms:dfix:{chat_id}:60"),
            InlineKeyboardButton(text="2m", callback_data=f"ms:dfix:{chat_id}:120"),
            InlineKeyboardButton(text="5m", callback_data=f"ms:dfix:{chat_id}:300"),
            InlineKeyboardButton(text="10m", callback_data=f"ms:dfix:{chat_id}:600"),
        ],
        [
            InlineKeyboardButton(text="✍️ Custom Fixed", callback_data=f"ms:dset:{chat_id}:durcust"),
            InlineKeyboardButton(text="🎲 Set Random (min,max)", callback_data=f"ms:dset:{chat_id}:durrand"),
        ],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"ms:backedit:{chat_id}")],
    ])


def format_kwcfg_text(chat_title: str, draft: Dict[str, Any]) -> str:
    on_s = "🟢 ON" if draft.get("keywords_enabled") else "⚪ OFF"
    kws = draft.get("keywords") or []
    mode = draft.get("keyword_match_mode", "contains")
    cool = int(draft.get("keyword_cooldown_sec", 5) or 0)
    kw_preview = ", ".join(html.escape(k) for k in kws[:20]) if kws else "<i>None configured</i>"
    return (
        f"<b>Manager — {html.escape(chat_title)}</b>\n"
        "🔑 <b>Target Keyword Scheduling</b>\n\n"
        f"• <b>Target Keywords:</b> {on_s}\n"
        f"• <b>Match Mode:</b> <code>{mode}</code>\n"
        f"• <b>Cooldown:</b> <code>{cool}s</code>\n"
        f"• <b>Configured ({len(kws)}):</b> {kw_preview}"
    )


def generate_kwcfg_keyboard(chat_id: int, draft: Dict[str, Any]) -> InlineKeyboardMarkup:
    on_s = "🟢 ON" if draft.get("keywords_enabled") else "⚪ OFF"
    mode = draft.get("keyword_match_mode", "contains")
    cool = int(draft.get("keyword_cooldown_sec", 5) or 0)
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=f"🔑 Keywords: {on_s}", callback_data=f"ms:dtog:{chat_id}:kw"),
            InlineKeyboardButton(text=f"🎯 Mode: {mode}", callback_data=f"ms:dtog:{chat_id}:kwmode"),
        ],
        [
            InlineKeyboardButton(text="➕ Add Keywords", callback_data=f"ms:dset:{chat_id}:kwadd"),
            InlineKeyboardButton(text="✏️ Replace All", callback_data=f"ms:dset:{chat_id}:kws"),
        ],
        [
            InlineKeyboardButton(text=f"⏱️ Cooldown: {cool}s", callback_data=f"ms:dset:{chat_id}:kwcool"),
            InlineKeyboardButton(text="🧹 Clear Keywords", callback_data=f"ms:dtog:{chat_id}:kwclr"),
        ],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"ms:backedit:{chat_id}")],
    ])


def format_btns_text(chat_title: str, draft: Dict[str, Any]) -> str:
    rows = draft.get("message", {}).get("buttons") or []
    lines = []
    for ri, row in enumerate(rows):
        if not row:
            continue
        items = " | ".join(f"[{html.escape(b['text'])} ({b.get('style', 'default')})]" for b in row)
        lines.append(f"Row {ri + 1}: {items}")
    body = "\n".join(lines) if lines else "<i>No inline URL buttons added yet.</i>"
    return (
        f"<b>Manager — {html.escape(chat_title)}</b>\n"
        "🔘 <b>Inline Button Builder</b>\n\n"
        f"{body}\n\n"
        "<i>Styles: default, primary (Blue), success (Green), danger (Red).</i>"
    )


def generate_btns_keyboard(chat_id: int, draft: Dict[str, Any]) -> InlineKeyboardMarkup:
    rows_ui: List[List[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(text="➕ Add Button", callback_data=f"ms:dset:{chat_id}:btnadd"),
            InlineKeyboardButton(text="➕ Add Row", callback_data=f"ms:btnrow:{chat_id}"),
        ]
    ]
    btn_rows = draft.get("message", {}).get("buttons") or []
    for ri, row in enumerate(btn_rows):
        for ci, b in enumerate(row):
            lbl = str(b.get("text") or "Btn")[:14]
            sty = str(b.get("style") or "default")[:3].upper()
            rows_ui.append([
                InlineKeyboardButton(text=f"✏️ {lbl}", callback_data=f"ms:btned:{chat_id}:{ri}:{ci}"),
                InlineKeyboardButton(text=f"🎨 {sty}", callback_data=f"ms:btnsty:{chat_id}:{ri}:{ci}"),
                InlineKeyboardButton(text="⬆️", callback_data=f"ms:btnup:{chat_id}:{ri}:{ci}"),
                InlineKeyboardButton(text="🗑️", callback_data=f"ms:btndel:{chat_id}:{ri}:{ci}"),
            ])
    rows_ui.append([
        InlineKeyboardButton(text="👁️ Preview Keyboard", callback_data=f"ms:btnprev:{chat_id}"),
        InlineKeyboardButton(text="🔙 Back", callback_data=f"ms:backedit:{chat_id}"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows_ui)


def format_schedlist_text(chat_title: str, schedules: List[Dict[str, Any]], page: int, delete_mode: bool = False) -> str:
    page_size = 5
    total_pages = max(1, (len(schedules) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    title = "🗑️ Delete Schedule" if delete_mode else "📋 Manage Schedules"
    if not schedules:
        return (
            f"<b>Manager — {html.escape(chat_title)}</b>\n"
            f"<b>{title}</b>\n\n<i>No local schedules found in this group.</i>"
        )
    return (
        f"<b>Manager — {html.escape(chat_title)}</b>\n"
        f"<b>{title}</b> (Page {page + 1}/{total_pages})\n"
        "Select a local schedule below:"
    )


def generate_schedlist_keyboard(chat_id: int, schedules: List[Dict[str, Any]], page: int, delete_mode: bool = False) -> InlineKeyboardMarkup:
    page_size = 5
    total_pages = max(1, (len(schedules) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    chunk = schedules[page * page_size:(page + 1) * page_size]
    rows: List[List[InlineKeyboardButton]] = []
    op = "delask" if delete_mode else "view"
    for s in chunk:
        icon = "🟢" if s.get("active") else "⏸️"
        rows.append([
            InlineKeyboardButton(
                text=f"{icon} {str(s.get('name', s['schedule_id']))[:28]}",
                callback_data=f"ms:{op}:{chat_id}:{s['schedule_id']}",
            )
        ])
    if total_pages > 1:
        nav = []
        nav_op = "delmenu" if delete_mode else "list"
        if page > 0:
            nav.append(InlineKeyboardButton(text="⬅️ Prev", callback_data=f"ms:{nav_op}:{chat_id}:{page - 1}"))
        if page + 1 < total_pages:
            nav.append(InlineKeyboardButton(text="Next ➡️", callback_data=f"ms:{nav_op}:{chat_id}:{page + 1}"))
        if nav:
            rows.append(nav)
    rows.append([InlineKeyboardButton(text="🔙 Back", callback_data=f"ms:menu:{chat_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def format_schedview_text(chat_title: str, s: Dict[str, Any], state: Optional[Dict[str, Any]]) -> str:
    st_lbl = "🟢 Active" if s.get("active") else "⏸️ Paused"
    dur_s = (
        f"ON ({'Random ' + format_duration_compact(s['min_seconds']) + '–' + format_duration_compact(s['max_seconds']) if s.get('duration_mode') == 'RANDOM' else 'Fixed ' + format_duration_compact(s.get('fixed_seconds', 60))})"
        if s.get("duration_enabled") else "OFF"
    )
    kw_s = f"ON ({len(s.get('keywords') or [])} keywords)" if s.get("keywords_enabled") else "OFF"
    last_ex = _fmt_ts(state.get("last_execution_at")) if state else "—"
    next_ex = _fmt_ts(state.get("next_execution_at")) if state else "—"
    lp_on = not bool((s.get("message") or {}).get("disable_web_page_preview", False))
    return (
        f"<b>Manager — {html.escape(chat_title)}</b>\n"
        f"📋 <b>Schedule Details</b>\n\n"
        f"• <b>Name:</b> <code>{html.escape(s.get('name', ''))}</code>\n"
        f"• <b>ID:</b> <code>{html.escape(s['schedule_id'])}</code>\n"
        f"• <b>Status:</b> {st_lbl}\n"
        f"• <b>Message:</b> <i>{html.escape(_draft_msg_summary(s))}</i>\n"
        f"• <b>Link Bubble:</b> {'🟢 ON' if lp_on else '⚪ OFF'}\n"
        f"• <b>Duration:</b> <code>{dur_s}</code>\n"
        f"• <b>Target Keywords:</b> <code>{kw_s}</code>\n"
        f"• <b>Auto Reply:</b> {'🟢 ON' if s.get('auto_reply') else '⚪ OFF'}\n"
        f"• <b>Delete Previous:</b> {'🟢 ON' if s.get('delete_previous') else '⚪ OFF'}\n"
        f"• <b>Pin Message:</b> {'🟢 ON' if s.get('pin_message') else '⚪ OFF'}\n"
        f"• <b>Del Pin Notif:</b> {'🟢 ON' if s.get('delete_pin_notif') else '⚪ OFF'}\n"
        f"• <b>Last Execution:</b> <code>{last_ex}</code>\n"
        f"• <b>Next Execution:</b> <code>{next_ex}</code>"
    )


def generate_schedview_keyboard(chat_id: int, s: Dict[str, Any]) -> InlineKeyboardMarkup:
    sid = s["schedule_id"]
    toggle_btn = (
        InlineKeyboardButton(text="⏸️ Pause Schedule", callback_data=f"ms:tog:{chat_id}:{sid}:pause")
        if s.get("active")
        else InlineKeyboardButton(text="▶️ Resume Schedule", callback_data=f"ms:tog:{chat_id}:{sid}:resume")
    )
    return InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="✏️ Edit Schedule", callback_data=f"ms:edit:{chat_id}:{sid}"),
            toggle_btn,
        ],
        [
            InlineKeyboardButton(text="👁️ Preview Message", callback_data=f"ms:prevs:{chat_id}:{sid}"),
            InlineKeyboardButton(text="🗑️ Delete Schedule", callback_data=f"ms:delask:{chat_id}:{sid}"),
        ],
        [InlineKeyboardButton(text="🔙 Back", callback_data=f"ms:list:{chat_id}:0")],
    ])


# ------------------------------------------------------------------
# Callback & Custom Input Handlers
# ------------------------------------------------------------------
async def handle_scheduler_callback(
    query: CallbackQuery,
    bot: Bot,
    engine: MessageSchedulerEngine,
    auth_checker: Callable[..., Awaitable[bool]],
    title_resolver: Callable[[Bot, int], Awaitable[str]],
    pending_input_map: Dict[int, Tuple[int, str]],
) -> None:
    """Processes all ms:* inline callbacks with strict group-local scope isolation."""
    parts = (query.data or "").split(":")
    if len(parts) < 3:
        await query.answer()
        return

    op = parts[1]
    try:
        chat_id = int(parts[2])
    except ValueError:
        await query.answer()
        return

    user_id = query.from_user.id
    sender_chat_id = query.message.sender_chat.id if (query.message and query.message.sender_chat) else None
    is_dm = query.message.chat.type == ChatType.PRIVATE if query.message else False

    if not await auth_checker(bot, chat_id, user_id, sender_chat_id=sender_chat_id, is_dm=is_dm):
        await query.answer("🔒 Only the Group Owner, Anonymous Admins, or Authorized Admins can manage local schedules.", show_alert=True)
        return

    chat_title = await title_resolver(bot, chat_id)

    async def _edit(txt: str, kb: InlineKeyboardMarkup) -> None:
        try:
            await query.message.edit_text(txt, reply_markup=kb, parse_mode=ParseMode.HTML)
        except Exception:
            pass

    if op == "menu":
        pending_input_map.pop(user_id, None)
        await _edit(format_schedmenu_text(chat_title, engine, chat_id), generate_schedmenu_keyboard(chat_id, is_dm=is_dm))
        await query.answer()
        return

    if op == "new":
        draft = _new_draft(chat_id, user_id)
        SCHED_DRAFTS[(user_id, chat_id)] = draft
        await _edit(format_schededit_text(chat_title, draft), generate_schededit_keyboard(chat_id, draft))
        await query.answer()
        return

    if op == "backedit":
        pending_input_map.pop(user_id, None)
        draft = _get_or_init_draft(user_id, chat_id)
        await _edit(format_schededit_text(chat_title, draft), generate_schededit_keyboard(chat_id, draft))
        await query.answer()
        return

    if op == "cancel":
        pending_input_map.pop(user_id, None)
        SCHED_DRAFTS.pop((user_id, chat_id), None)
        await _edit(format_schedmenu_text(chat_title, engine, chat_id), generate_schedmenu_keyboard(chat_id, is_dm=is_dm))
        await query.answer("Cancelled.")
        return

    if op == "list" or op == "delmenu":
        page = int(parts[3]) if len(parts) > 3 and parts[3].isdigit() else 0
        local_list = engine.list_local_schedules(chat_id)
        del_mode = (op == "delmenu")
        await _edit(
            format_schedlist_text(chat_title, local_list, page, delete_mode=del_mode),
            generate_schedlist_keyboard(chat_id, local_list, page, delete_mode=del_mode),
        )
        await query.answer()
        return

    if op in ("view", "edit", "tog", "delask", "delok", "prevs"):
        sid = parts[3] if len(parts) > 3 else ""
        # STRICT ISOLATION: reject GLOBAL or foreign-group schedule IDs
        s = sanitize_schedule_for_group_admin(engine.get_schedule(sid), chat_id)
        if not s:
            await query.answer("🔒 Access denied: schedule does not belong to this group.", show_alert=True)
            return

        if op == "view":
            st = engine.get_primary_group_state(sid, chat_id)
            await _edit(format_schedview_text(chat_title, s, st), generate_schedview_keyboard(chat_id, s))
            await query.answer()
            return

        if op == "edit":
            draft = copy.deepcopy(s)
            draft["_editing_id"] = sid
            SCHED_DRAFTS[(user_id, chat_id)] = draft
            await _edit(format_schededit_text(chat_title, draft), generate_schededit_keyboard(chat_id, draft))
            await query.answer()
            return

        if op == "tog":
            act = parts[4] if len(parts) > 4 else "pause"
            updated = await engine.set_schedule_active(sid, act == "resume")
            if updated:
                st = engine.get_primary_group_state(sid, chat_id)
                await _edit(format_schedview_text(chat_title, updated, st), generate_schedview_keyboard(chat_id, updated))
                await query.answer("▶️ Schedule resumed." if act == "resume" else "⏸️ Schedule paused.")
            return

        if op == "prevs":
            target_cid = user_id if is_dm else chat_id
            await engine.send_preview(bot, target_cid, s)
            await query.answer("👁️ Preview sent!")
            return

        if op == "delask":
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [
                    InlineKeyboardButton(text="🗑️ Confirm Delete", callback_data=f"ms:delok:{chat_id}:{sid}"),
                    InlineKeyboardButton(text="❌ Cancel", callback_data=f"ms:view:{chat_id}:{sid}"),
                ]
            ])
            await _edit(
                f"⚠️ <b>Confirm Permanent Deletion</b>\n\n"
                f"Delete local schedule <code>{html.escape(s.get('name', sid))}</code> [<code>{html.escape(sid)}</code>]?",
                kb,
            )
            await query.answer()
            return

        if op == "delok":
            await engine.delete_schedule(sid)
            local_list = engine.list_local_schedules(chat_id)
            await _edit(
                format_schedlist_text(chat_title, local_list, 0, delete_mode=False),
                generate_schedlist_keyboard(chat_id, local_list, 0, delete_mode=False),
            )
            await query.answer("🗑️ Schedule deleted.")
            return

    # Draft controls
    draft = _get_or_init_draft(user_id, chat_id)

    if op == "dtog":
        field = parts[3] if len(parts) > 3 else ""
        if field == "delprev":
            draft["delete_previous"] = not bool(draft.get("delete_previous"))
        elif field == "dur":
            draft["duration_enabled"] = not bool(draft.get("duration_enabled"))
        elif field == "reply":
            draft["auto_reply"] = not bool(draft.get("auto_reply"))
        elif field == "pin":
            draft["pin_message"] = not bool(draft.get("pin_message"))
        elif field == "delpin":
            draft["delete_pin_notif"] = not bool(draft.get("delete_pin_notif"))
        elif field == "kw":
            draft["keywords_enabled"] = not bool(draft.get("keywords_enabled"))
        elif field == "linkprev":
            m_obj = draft.setdefault("message", {})
            m_obj["disable_web_page_preview"] = not bool(m_obj.get("disable_web_page_preview", False))
        elif field == "durmode":
            draft["duration_mode"] = "RANDOM" if draft.get("duration_mode") == "FIXED" else "FIXED"
        elif field == "kwmode":
            modes = ["contains", "whole_word", "exact"]
            cur = draft.get("keyword_match_mode", "contains")
            draft["keyword_match_mode"] = modes[(modes.index(cur) + 1) % len(modes)] if cur in modes else "contains"
        elif field == "kwclr":
            draft["keywords"] = []

        if field in ("durmode",):
            st = engine.get_primary_group_state(draft["_editing_id"], chat_id) if draft.get("_editing_id") else None
            await _edit(format_durcfg_text(chat_title, draft, st), generate_durcfg_keyboard(chat_id, draft))
        elif field in ("kwmode", "kwclr"):
            await _edit(format_kwcfg_text(chat_title, draft), generate_kwcfg_keyboard(chat_id, draft))
        else:
            await _edit(format_schededit_text(chat_title, draft), generate_schededit_keyboard(chat_id, draft))
        await query.answer("Updated.")
        return

    if op == "durcfg":
        st = engine.get_primary_group_state(draft["_editing_id"], chat_id) if draft.get("_editing_id") else None
        await _edit(format_durcfg_text(chat_title, draft, st), generate_durcfg_keyboard(chat_id, draft))
        await query.answer()
        return

    if op == "dfix":
        sec = max(5, int(parts[3])) if len(parts) > 3 and parts[3].isdigit() else 60
        draft["duration_enabled"] = True
        draft["duration_mode"] = "FIXED"
        draft["fixed_seconds"] = sec
        st = engine.get_primary_group_state(draft["_editing_id"], chat_id) if draft.get("_editing_id") else None
        await _edit(format_durcfg_text(chat_title, draft, st), generate_durcfg_keyboard(chat_id, draft))
        await query.answer(f"Fixed interval: {format_duration_compact(sec)}")
        return

    if op == "kwcfg":
        await _edit(format_kwcfg_text(chat_title, draft), generate_kwcfg_keyboard(chat_id, draft))
        await query.answer()
        return

    if op == "btns":
        await _edit(format_btns_text(chat_title, draft), generate_btns_keyboard(chat_id, draft))
        await query.answer()
        return

    if op == "btnrow":
        draft["message"].setdefault("buttons", []).append([])
        await _edit(format_btns_text(chat_title, draft), generate_btns_keyboard(chat_id, draft))
        await query.answer("Added empty button row.")
        return

    if op in ("btnsty", "btnup", "btndel", "btned"):
        try:
            ri = int(parts[3])
            ci = int(parts[4])
        except (ValueError, IndexError):
            await query.answer()
            return
        btn_rows = draft["message"].get("buttons") or []
        if not (0 <= ri < len(btn_rows) and 0 <= ci < len(btn_rows[ri])):
            await query.answer()
            return
        if op == "btnsty":
            cur_s = btn_rows[ri][ci].get("style", "default")
            idx = BUTTON_STYLES.index(cur_s) if cur_s in BUTTON_STYLES else 0
            btn_rows[ri][ci]["style"] = BUTTON_STYLES[(idx + 1) % len(BUTTON_STYLES)]
        elif op == "btndel":
            btn_rows[ri].pop(ci)
            draft["message"]["buttons"] = [r for r in btn_rows if r]
        elif op == "btnup":
            if ci > 0:
                btn_rows[ri][ci - 1], btn_rows[ri][ci] = btn_rows[ri][ci], btn_rows[ri][ci - 1]
            elif ri > 0:
                item = btn_rows[ri].pop(ci)
                btn_rows[ri - 1].append(item)
                draft["message"]["buttons"] = [r for r in btn_rows if r]
        elif op == "btned":
            if not is_dm:
                await query.answer("Open settings in Private DM to edit button text/URL.", show_alert=True)
                return
            pending_input_map[user_id] = (chat_id, f"sched_btned:{ri}:{ci}")
            await bot.send_message(
                chat_id=user_id,
                text="✏️ Send updated button as <code>Title | https://url | style</code> (style: default/primary/success/danger).\n<i>Send /cancel to abort.</i>",
                parse_mode=ParseMode.HTML,
            )
            await query.answer("Send updated button in DM...")
            return
        await _edit(format_btns_text(chat_title, draft), generate_btns_keyboard(chat_id, draft))
        await query.answer("Updated.")
        return

    if op == "btnprev":
        kb = build_aiogram_keyboard(draft.get("message", {}).get("buttons") or [])
        if not kb:
            await query.answer("Add at least one button first.", show_alert=True)
            return
        try:
            await bot.send_message(
                chat_id=user_id if is_dm else chat_id,
                text="🔘 <b>Inline Keyboard Preview</b>",
                reply_markup=kb,
                parse_mode=ParseMode.HTML,
            )
        except Exception:
            kb_def = build_aiogram_keyboard(draft.get("message", {}).get("buttons") or [], force_default_style=True)
            await bot.send_message(
                chat_id=user_id if is_dm else chat_id,
                text="🔘 <b>Inline Keyboard Preview</b>",
                reply_markup=kb_def,
                parse_mode=ParseMode.HTML,
            )
        await query.answer("Keyboard preview sent!")
        return

    if op == "prev":
        try:
            MessageScheduleModel.model_validate({k: v for k, v in draft.items() if k != "_editing_id"})
            if not draft.get("message", {}).get("text") and not draft.get("message", {}).get("media_file_id") and not draft.get("message", {}).get("media_url") and not draft.get("message", {}).get("media_items"):
                await query.answer("Set a message first before previewing.", show_alert=True)
                return
            await engine.send_preview(bot, user_id if is_dm else chat_id, draft)
            await query.answer("👁️ Preview sent!")
        except Exception as e:
            await query.answer(f"Preview error: {e}", show_alert=True)
        return

    if op == "save":
        clean_payload = {k: v for k, v in copy.deepcopy(draft).items() if k != "_editing_id"}
        clean_payload["scope"] = "GROUP"
        clean_payload["chat_id"] = int(chat_id)
        msg_obj = clean_payload.get("message") or {}
        if not any([
            (msg_obj.get("text") or "").strip(),
            msg_obj.get("media_file_id"),
            msg_obj.get("media_url"),
            len(msg_obj.get("media_items") or []) >= 2,
        ]):
            await query.answer("⚠️ Set a message text or media before saving.", show_alert=True)
            return
        try:
            edit_id = draft.get("_editing_id")
            if edit_id:
                existing = sanitize_schedule_for_group_admin(engine.get_schedule(edit_id), chat_id)
                if not existing:
                    await query.answer("🔒 Access denied.", show_alert=True)
                    return
                await engine.update_schedule(edit_id, clean_payload, reset_timers=True)
            else:
                await engine.create_schedule(clean_payload)
        except Exception as e:
            await query.answer(f"Validation error: {e}", show_alert=True)
            return
        SCHED_DRAFTS.pop((user_id, chat_id), None)
        pending_input_map.pop(user_id, None)
        await _edit(format_schedmenu_text(chat_title, engine, chat_id), generate_schedmenu_keyboard(chat_id, is_dm=is_dm))
        await query.answer("✅ Schedule saved & activated!")
        return

    if op == "dset":
        field = parts[3] if len(parts) > 3 else ""
        if not is_dm:
            await query.answer("Open Settings in Private DM to enter custom text/media.", show_alert=True)
            return
        prompts = {
            "name": "🏷️ <b>Set Schedule Name</b>\n\nSend a name (1–80 chars). <i>Send /cancel to abort.</i>",
            "msg": (
                "💬 <b>Set Scheduled Message</b>\n\n"
                "Send any of:\n"
                "• Text / HTML formatted text / links\n"
                "• Photo, Video, GIF, Audio, Document, or Media Album (with optional caption)\n"
                "• Direct media URL (<code>https://...</code>)\n\n"
                "<i>Send /cancel to abort.</i>"
            ),
            "durcust": "⏱️ <b>Set Custom Fixed Duration</b>\n\nSend duration (e.g. <code>10s</code>, <code>30s</code>, <code>1m</code>, <code>2m</code>, <code>15m</code>). Minimum: <code>5s</code>.\n<i>Send /cancel to abort.</i>",
            "durrand": "🎲 <b>Set Random Duration Range</b>\n\nSend <code>min,max</code> (e.g. <code>10s,2m</code> or <code>30s,5m</code>).\n<i>Send /cancel to abort.</i>",
            "kws": "🔑 <b>Set Target Keywords</b>\n\nSend comma-separated keywords (e.g. <code>hello, help, price, good morning</code>).\n<i>Send /cancel to abort.</i>",
            "kwadd": "➕ <b>Add Target Keywords</b>\n\nSend comma-separated keywords to append.\n<i>Send /cancel to abort.</i>",
            "kwcool": "⏱️ <b>Set Keyword Cooldown</b>\n\nSend cooldown in seconds (e.g. <code>0</code>, <code>5</code>, <code>30</code>).\n<i>Send /cancel to abort.</i>",
            "btnadd": (
                "🔘 <b>Add Inline URL Button</b>\n\n"
                "Send: <code>Title | https://example.com | style</code>\n"
                "Styles: <code>default</code>, <code>primary</code> (Blue), <code>success</code> (Green), <code>danger</code> (Red)\n"
                "<i>Send /cancel to abort.</i>"
            ),
        }
        prompt = prompts.get(field)
        if not prompt:
            await query.answer()
            return
        pending_input_map[user_id] = (chat_id, f"sched_{field}")
        await bot.send_message(chat_id=user_id, text=prompt, parse_mode=ParseMode.HTML)
        await query.answer("Send input in DM...")
        return

    await query.answer()


async def handle_scheduler_dm_input(
    message: Message,
    bot: Bot,
    chat_id: int,
    subname: str,
    engine: MessageSchedulerEngine,
    auth_checker: Callable[..., Awaitable[bool]],
    title_resolver: Callable[[Bot, int], Awaitable[str]],
    pending_input_map: Dict[int, Tuple[int, str]],
    dm_sender: Callable[..., Awaitable[Any]],
) -> bool:
    """
    Handles DM custom text/media inputs for subname starting with 'sched_'.
    Returns True if handled.
    """
    if not subname.startswith("sched_"):
        return False

    user_id = message.from_user.id if message.from_user else 0
    if not await auth_checker(bot, chat_id, user_id, is_dm=True):
        await dm_sender(bot, user_id, "❌ You are not authorized to manage local schedules for this group.")
        return True

    draft = _get_or_init_draft(user_id, chat_id)
    chat_title = await title_resolver(bot, chat_id)
    raw_text = (message.text or message.caption or "").strip()
    html_body = (getattr(message, "html_text", None) or raw_text or "").strip()

    if subname == "sched_name":
        if not raw_text or len(raw_text) > 80:
            pending_input_map[user_id] = (chat_id, subname)
            await dm_sender(bot, user_id, "❌ Name must be 1–80 characters. Send again or /cancel.")
            return True
        draft["name"] = re.sub(r"\s+", " ", raw_text).strip()
        await dm_sender(bot, user_id, format_schededit_text(chat_title, draft), reply_markup=generate_schededit_keyboard(chat_id, draft))
        return True

    if subname == "sched_msg":
        m = draft["message"]
        media_item: Optional[Dict[str, Any]] = None
        if getattr(message, "photo", None):
            media_item = {"type": "photo", "file_id": message.photo[-1].file_id, "url": None, "caption": html_body}
        elif getattr(message, "video", None):
            media_item = {"type": "video", "file_id": message.video.file_id, "url": None, "caption": html_body}
        elif getattr(message, "animation", None):
            media_item = {"type": "animation", "file_id": message.animation.file_id, "url": None, "caption": html_body}
        elif getattr(message, "audio", None):
            media_item = {"type": "audio", "file_id": message.audio.file_id, "url": None, "caption": html_body}
        elif getattr(message, "document", None):
            media_item = {"type": "document", "file_id": message.document.file_id, "url": None, "caption": html_body}

        mg_id = getattr(message, "media_group_id", None)
        if media_item and mg_id:
            # Accumulate album items across rapid Telegram album updates
            if m.get("_mg_id") != mg_id:
                m["_mg_id"] = mg_id
                m["media_items"] = []
                m["caption"] = html_body
            m["media_items"].append(media_item)
            if len(m["media_items"]) >= 2:
                m["msg_type"] = "media_group"
                m["media_file_id"] = None
                m["media_url"] = None
            else:
                m["msg_type"] = media_item["type"]
                m["media_file_id"] = media_item["file_id"]
            pending_input_map[user_id] = (chat_id, subname)
            t_key = (user_id, chat_id, str(mg_id))
            old_t = _ALBUM_DEBOUNCE_TASKS.pop(t_key, None)
            if old_t and not old_t.done():
                old_t.cancel()

            async def _finalize_album() -> None:
                await asyncio.sleep(0.7)
                pending_input_map.pop(user_id, None)
                m.pop("_mg_id", None)
                await dm_sender(bot, user_id, format_schededit_text(chat_title, draft), reply_markup=generate_schededit_keyboard(chat_id, draft))

            _ALBUM_DEBOUNCE_TASKS[t_key] = asyncio.create_task(_finalize_album())
            return True

        if media_item:
            m["msg_type"] = media_item["type"]
            m["media_file_id"] = media_item["file_id"]
            m["media_url"] = None
            m["media_items"] = []
            m["caption"] = html_body
            m["text"] = ""
        elif raw_text:
            m["msg_type"] = "text"
            m["text"] = html_body
            m["caption"] = ""
            m["media_file_id"] = None
            m["media_url"] = None
            m["media_items"] = []
        else:
            pending_input_map[user_id] = (chat_id, subname)
            await dm_sender(bot, user_id, "❌ Unsupported empty message. Send text, media, or /cancel.")
            return True

        await dm_sender(bot, user_id, format_schededit_text(chat_title, draft), reply_markup=generate_schededit_keyboard(chat_id, draft))
        return True

    if subname == "sched_durcust":
        sec = parse_duration_seconds(raw_text)
        if sec is None:
            pending_input_map[user_id] = (chat_id, subname)
            await dm_sender(bot, user_id, "❌ Invalid duration. Use e.g. <code>10s</code>, <code>30s</code>, <code>2m</code>, <code>15m</code> (min 5s), or /cancel.")
            return True
        draft["duration_enabled"] = True
        draft["duration_mode"] = "FIXED"
        draft["fixed_seconds"] = sec
        await dm_sender(bot, user_id, format_durcfg_text(chat_title, draft), reply_markup=generate_durcfg_keyboard(chat_id, draft))
        return True

    if subname == "sched_durrand":
        rng = parse_random_duration_range(raw_text)
        if rng is None:
            pending_input_map[user_id] = (chat_id, subname)
            await dm_sender(bot, user_id, "❌ Invalid range. Send <code>min,max</code> (e.g. <code>10s,2m</code>) with min &lt;= max and &gt;= 5s, or /cancel.")
            return True
        draft["duration_enabled"] = True
        draft["duration_mode"] = "RANDOM"
        draft["min_seconds"], draft["max_seconds"] = rng
        await dm_sender(bot, user_id, format_durcfg_text(chat_title, draft), reply_markup=generate_durcfg_keyboard(chat_id, draft))
        return True

    if subname in ("sched_kws", "sched_kwadd"):
        new_kws = normalize_keywords(raw_text)
        if not new_kws:
            pending_input_map[user_id] = (chat_id, subname)
            await dm_sender(bot, user_id, "❌ No valid keywords detected. Send comma-separated keywords or /cancel.")
            return True
        if subname == "sched_kwadd":
            draft["keywords"] = normalize_keywords(list(draft.get("keywords") or []) + new_kws)
        else:
            draft["keywords"] = new_kws
        draft["keywords_enabled"] = True
        await dm_sender(bot, user_id, format_kwcfg_text(chat_title, draft), reply_markup=generate_kwcfg_keyboard(chat_id, draft))
        return True

    if subname == "sched_kwcool":
        if not raw_text.isdigit() or int(raw_text) < 0 or int(raw_text) > 86400:
            pending_input_map[user_id] = (chat_id, subname)
            await dm_sender(bot, user_id, "❌ Send an integer cooldown in seconds (0–86400), or /cancel.")
            return True
        draft["keyword_cooldown_sec"] = int(raw_text)
        await dm_sender(bot, user_id, format_kwcfg_text(chat_title, draft), reply_markup=generate_kwcfg_keyboard(chat_id, draft))
        return True

    if subname == "sched_btnadd" or subname.startswith("sched_btned:"):
        parts = [p.strip() for p in raw_text.split("|")]
        if len(parts) < 2:
            pending_input_map[user_id] = (chat_id, subname)
            await dm_sender(bot, user_id, "❌ Format: <code>Title | https://url | style</code> (style optional), or /cancel.")
            return True
        b_title = parts[0][:64]
        b_url = validate_button_url(parts[1])
        b_style = parts[2].lower() if len(parts) >= 3 else "default"
        style_alias = {"blue": "primary", "green": "success", "red": "danger"}
        b_style = style_alias.get(b_style, b_style)
        if b_style not in BUTTON_STYLES:
            b_style = "default"
        if not b_title or not b_url:
            pending_input_map[user_id] = (chat_id, subname)
            await dm_sender(bot, user_id, "❌ Invalid button title or URL (must use http://, https://, or tg://). Try again or /cancel.")
            return True

        btn_rows = draft["message"].setdefault("buttons", [])
        if subname == "sched_btnadd":
            if not btn_rows:
                btn_rows.append([])
            btn_rows[-1].append({"text": b_title, "url": b_url, "style": b_style, "row": len(btn_rows) - 1, "col": len(btn_rows[-1])})
        else:
            _, r_s, c_s = subname.split(":", 2)
            ri, ci = int(r_s), int(c_s)
            if 0 <= ri < len(btn_rows) and 0 <= ci < len(btn_rows[ri]):
                btn_rows[ri][ci] = {"text": b_title, "url": b_url, "style": b_style, "row": ri, "col": ci}
        await dm_sender(bot, user_id, format_btns_text(chat_title, draft), reply_markup=generate_btns_keyboard(chat_id, draft))
        return True

    return False
