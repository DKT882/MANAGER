"""
3-Page Media Block UI Renderer, Style-Fallback Keyboard Builder,
Mute/Ban Duration & Uppercase Threshold Controls, and Callback/DM Input Handlers.
"""

from __future__ import annotations

import html
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from .catalog import (
    CATEGORY_MAP,
    DEFAULT_BAN_DURATION_SEC,
    DEFAULT_MUTE_DURATION_SEC,
    MEDIA_BAN_DURATION_PRESETS,
    MEDIA_MUTE_DURATION_PRESETS,
    MEDIA_TARGET_LABELS,
    MEDIA_TARGET_MODES,
    PAGE_CATEGORIES,
    PUNISHMENT_ICONS,
    PUNISHMENT_LABELS,
    PUNISHMENT_ORDER,
    get_category_rule,
    get_normalized_media_rules,
    normalize_media_target,
    set_category_punishment,
    toggle_category_delete,
)

UPPERCASE_PRESETS: Tuple[Tuple[int, int, str], ...] = (
    (6, 65, "Strict 6+/65%"),
    (8, 70, "Default 8+/70%"),
    (12, 80, "Relaxed 12+/80%"),
    (20, 85, "Lenient 20+/85%"),
)


def _fmt_duration(seconds: int) -> str:
    sec = int(seconds or 0)
    if sec <= 0:
        return "Permanent"
    if sec % 86400 == 0:
        return f"{sec // 86400}d"
    if sec % 3600 == 0:
        return f"{sec // 3600}h"
    if sec % 60 == 0:
        return f"{sec // 60}m"
    return f"{sec}s"


def _fmt_duration_long(seconds: int) -> str:
    sec = int(seconds or 0)
    if sec <= 0:
        return "Off (Permanent)"
    parts: List[str] = []
    for unit_sec, singular, plural in (
        (2592000, "month", "months"),
        (86400, "day", "days"),
        (3600, "hour", "hours"),
        (60, "minute", "minutes"),
        (1, "second", "seconds"),
    ):
        if sec >= unit_sec:
            qty, sec = divmod(sec, unit_sec)
            parts.append(f"{qty} {singular if qty == 1 else plural}")
    return " ".join(parts) if parts else "0 seconds"


def _make_btn(
    text: str,
    callback_data: str,
    style: Optional[str] = None,
    force_default_style: bool = False,
) -> InlineKeyboardButton:
    if style and not force_default_style:
        try:
            return InlineKeyboardButton(text=text, callback_data=callback_data, style=style)
        except TypeError:
            pass
    return InlineKeyboardButton(text=text, callback_data=callback_data)


def format_media_block_text(chat_title: str, settings: Dict[str, Any], page: int = 1) -> str:
    page_num = page if page in (1, 2, 3) else 1
    rules = get_normalized_media_rules(settings)
    specs = PAGE_CATEGORIES[page_num]

    mute_sec = int(settings.get("media_mute_duration", settings.get("flood_duration", DEFAULT_MUTE_DURATION_SEC)))
    ban_sec = int(settings.get("media_ban_duration", settings.get("warn_duration", DEFAULT_BAN_DURATION_SEC)))
    target_mode = normalize_media_target(settings.get("media_target", "members"))
    target_lbl = MEDIA_TARGET_LABELS.get(target_mode, "👥 Members")

    lines: List[str] = [
        f"<b>{html.escape(chat_title)}</b>",
        f"📸 <b>Media Block</b> (Page {page_num}/3)",
        "",
        "❕ = Warn | ❗ = Kick",
        "🔇 = Mute | 🚷 = Ban",
        "🗑️ = Deletion",
        "☑️ = Off",
        "────────────────────",
    ]

    if page_num == 1:
        lines.append(
            "💡 This first page shows the types of media content "
            "<u>we recommend blocking</u>, as they are commonly used for malicious purposes."
        )
        lines.append("")

    for spec in specs:
        if not spec.api_supported:
            lines.append(f"{spec.icon} {spec.label} = ⚠️ Unsupported")
            continue
        r = rules.get(spec.key) or get_category_rule(settings, spec.key)
        pun = r.get("punishment", "off")
        pun_txt = PUNISHMENT_LABELS.get(pun, "☑️ Off")
        del_txt = " + 🗑️" if r.get("delete") else ""
        lines.append(f"{spec.icon} {spec.label} = {pun_txt}{del_txt}")

    lines.append("")
    lines.append(
        f"⏱️ <i>Mute:</i> <code>{_fmt_duration(mute_sec)}</code> | "
        f"<i>Ban:</i> <code>{_fmt_duration(ban_sec)}</code> | "
        f"<i>Target:</i> <code>{target_lbl}</code>"
    )
    return "\n".join(lines)


def generate_media_block_keyboard(
    chat_id: int,
    settings: Dict[str, Any],
    page: int = 1,
    is_dm: bool = False,
    force_default_style: bool = False,
) -> InlineKeyboardMarkup:
    page_num = page if page in (1, 2, 3) else 1
    prefix = "dm:" if is_dm else "set:"
    rules = get_normalized_media_rules(settings)
    specs = PAGE_CATEGORIES[page_num]

    rows: List[List[InlineKeyboardButton]] = []
    for spec in specs:
        r = rules.get(spec.key) or get_category_rule(settings, spec.key)
        active_pun = r.get("punishment", "off")
        del_on = bool(r.get("delete", False))

        row: List[InlineKeyboardButton] = [
            _make_btn(
                spec.icon,
                f"{prefix}mb:info:{chat_id}:{page_num}:{spec.key}",
                style="primary",
                force_default_style=force_default_style,
            )
        ]

        for pun in PUNISHMENT_ORDER:
            is_selected = spec.api_supported and (active_pun == pun)
            row.append(
                _make_btn(
                    PUNISHMENT_ICONS[pun],
                    f"{prefix}mb:pun:{chat_id}:{page_num}:{spec.key}:{pun}",
                    style="success" if is_selected else None,
                    force_default_style=force_default_style,
                )
            )

        del_icon = "🗑️" if spec.delete_supported else "🚫"
        row.append(
            _make_btn(
                del_icon,
                f"{prefix}mb:del:{chat_id}:{page_num}:{spec.key}",
                style="success" if (del_on and spec.delete_supported) else None,
                force_default_style=force_default_style,
            )
        )
        rows.append(row)

    # Page navigation: •1• | 2 | 3
    nav_row: List[InlineKeyboardButton] = []
    for p in (1, 2, 3):
        lbl = f"•{p}•" if p == page_num else str(p)
        nav_row.append(
            _make_btn(
                lbl,
                f"{prefix}mb:page:{chat_id}:{p}",
                style="primary" if p == page_num else None,
                force_default_style=force_default_style,
            )
        )
    rows.append(nav_row)

    # Target scope selector: 👥 Members | 🛡️ Admins | 🌐 Both
    cur_target = normalize_media_target(settings.get("media_target", "members"))
    rows.append(
        [
            _make_btn(
                MEDIA_TARGET_LABELS[m],
                f"{prefix}mb:scope:{chat_id}:{page_num}:{m}",
                style="success" if cur_target == m else None,
                force_default_style=force_default_style,
            )
            for m in MEDIA_TARGET_MODES
        ]
    )

    # Bottom bar: Back | Mute/Ban Duration
    rows.append(
        [
            _make_btn(
                "🔙 Back",
                f"{prefix}menu:main:{chat_id}",
                force_default_style=force_default_style,
            ),
            _make_btn(
                "🔇🕒🚷 Durations",
                f"{prefix}mb:dur:{chat_id}:{page_num}",
                force_default_style=force_default_style,
            ),
        ]
    )

    return InlineKeyboardMarkup(inline_keyboard=rows)


def format_media_durations_text(chat_title: str, settings: Dict[str, Any]) -> str:
    mute_sec = int(settings.get("media_mute_duration", settings.get("flood_duration", DEFAULT_MUTE_DURATION_SEC)))
    ban_sec = int(settings.get("media_ban_duration", settings.get("warn_duration", DEFAULT_BAN_DURATION_SEC)))
    min_letters = int(settings.get("uppercase_min_letters", 8))
    min_pct = int(settings.get("uppercase_min_percent", 70))

    return (
        f"<b>{html.escape(chat_title)}</b>\n"
        "🔇🕒🚷 <b>Media Block — Punishment Durations</b>\n\n"
        f"🔇 <b>Mute Duration:</b> <code>{_fmt_duration_long(mute_sec)}</code>\n"
        f"🚷 <b>Ban Duration:</b> <code>{_fmt_duration_long(ban_sec)}</code>\n"
        f"🆎 <b>Uppercase Limit:</b> <code>{min_letters}+ letters &amp; ≥{min_pct}% CAPS</code>\n\n"
        "<i>Minimum: 30 seconds | Maximum: 365 days\n"
        "Tap Set Mute / Set Ban to enter any custom duration.</i>"
    )


def generate_media_durations_keyboard(
    chat_id: int,
    settings: Dict[str, Any],
    page: int = 1,
    is_dm: bool = False,
    force_default_style: bool = False,
) -> InlineKeyboardMarkup:
    prefix = "dm:" if is_dm else "set:"
    page_num = page if page in (1, 2, 3) else 1
    mute_sec = int(settings.get("media_mute_duration", settings.get("flood_duration", DEFAULT_MUTE_DURATION_SEC)))
    ban_sec = int(settings.get("media_ban_duration", settings.get("warn_duration", DEFAULT_BAN_DURATION_SEC)))
    min_letters = int(settings.get("uppercase_min_letters", 8))
    min_pct = int(settings.get("uppercase_min_percent", 70))

    rows: List[List[InlineKeyboardButton]] = [
        [
            _make_btn(
                "🔇 Set Mute Duration",
                f"{prefix}mb:custm:{chat_id}:{page_num}",
                style="primary",
                force_default_style=force_default_style,
            ),
            _make_btn(
                "🚷 Set Ban Duration",
                f"{prefix}mb:custb:{chat_id}:{page_num}",
                style="primary",
                force_default_style=force_default_style,
            ),
        ],
        [
            _make_btn(
                f"{'✅ ' if mute_sec == 900 else '🔇 '}15m",
                f"{prefix}mb:setm:{chat_id}:{page_num}:900",
                style="success" if mute_sec == 900 else None,
                force_default_style=force_default_style,
            ),
            _make_btn(
                f"{'✅ ' if mute_sec == 3600 else '🔇 '}1h",
                f"{prefix}mb:setm:{chat_id}:{page_num}:3600",
                style="success" if mute_sec == 3600 else None,
                force_default_style=force_default_style,
            ),
            _make_btn(
                f"{'✅ ' if mute_sec == 0 else '🔇 '}Perm",
                f"{prefix}mb:setm:{chat_id}:{page_num}:0",
                style="success" if mute_sec == 0 else None,
                force_default_style=force_default_style,
            ),
        ],
        [
            _make_btn(
                f"{'✅ ' if ban_sec == 86400 else '🚷 '}1d",
                f"{prefix}mb:setb:{chat_id}:{page_num}:86400",
                style="success" if ban_sec == 86400 else None,
                force_default_style=force_default_style,
            ),
            _make_btn(
                f"{'✅ ' if ban_sec == 604800 else '🚷 '}7d",
                f"{prefix}mb:setb:{chat_id}:{page_num}:604800",
                style="success" if ban_sec == 604800 else None,
                force_default_style=force_default_style,
            ),
            _make_btn(
                f"{'✅ ' if ban_sec == 0 else '🚷 '}Perm",
                f"{prefix}mb:setb:{chat_id}:{page_num}:0",
                style="success" if ban_sec == 0 else None,
                force_default_style=force_default_style,
            ),
        ],
    ]

    # Uppercase thresholds (2 per row, clean fit)
    upp_row: List[InlineKeyboardButton] = []
    for ml, mp, label in UPPERCASE_PRESETS:
        active = (min_letters == ml and min_pct == mp)
        upp_row.append(
            _make_btn(
                f"{'✅ ' if active else '🆎 '}{label}",
                f"{prefix}mb:upp:{chat_id}:{page_num}:{ml}:{mp}",
                style="success" if active else None,
                force_default_style=force_default_style,
            )
        )
        if len(upp_row) == 2:
            rows.append(upp_row)
            upp_row = []
    if upp_row:
        rows.append(upp_row)

    rows.append([_make_btn("🔙 Back to Media Block", f"{prefix}mb:page:{chat_id}:{page_num}", force_default_style=force_default_style)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _edit_with_style_fallback(
    query: CallbackQuery,
    text: str,
    build_kb: Callable[[bool], InlineKeyboardMarkup],
) -> bool:
    kb = build_kb(False)
    try:
        if query.message:
            await query.message.edit_text(text, reply_markup=kb, parse_mode=ParseMode.HTML)
        return True
    except TelegramBadRequest as e:
        low = str(e).lower()
        if "message is not modified" in low:
            return True
        if "style" in low or "button" in low or "reply_markup" in low:
            try:
                if query.message:
                    await query.message.edit_text(text, reply_markup=build_kb(True), parse_mode=ParseMode.HTML)
                return True
            except TelegramBadRequest as e2:
                return "message is not modified" in str(e2).lower()
        return False
    except Exception:
        return False


def _rollback_single_category(settings: Dict[str, Any], key: str, old_rule: Dict[str, Any]) -> None:
    """Rolls back ONLY one category rule without touching concurrent edits by other admins."""
    rules = get_normalized_media_rules(settings)
    rules[key] = dict(old_rule)
    spec = CATEGORY_MAP.get(key)
    if spec and spec.legacy_flag:
        settings[spec.legacy_flag] = (old_rule.get("punishment", "off") != "off") or bool(old_rule.get("delete", False))
    settings["_media_active_flag"] = any(
        r.get("punishment", "off") != "off" or bool(r.get("delete", False))
        for k, r in rules.items()
        if CATEGORY_MAP.get(k) and CATEGORY_MAP[k].api_supported
    )


def _rollback_fields(settings: Dict[str, Any], old_fields: Dict[str, Any]) -> None:
    """Rolls back ONLY the exact scalar setting fields touched by an operation."""
    for k, v in old_fields.items():
        if v is None:
            settings.pop(k, None)
        else:
            settings[k] = v


async def handle_media_block_callback(
    query: CallbackQuery,
    bot: Bot,
    chat_id: int,
    parts: List[str],
    settings: Dict[str, Any],
    chat_title: str,
    is_dm: bool,
    persist_atomic_fn: Callable[[int, str, Dict[str, Any], Dict[str, Any]], Awaitable[bool]],
    pending_input_map: Dict[int, Tuple[int, str]],
    dm_sender: Callable[..., Awaitable[Any]],
) -> None:
    """
    Handles all `<prefix>mb:<subop>:<chat_id>:...` callbacks after authorization is verified.
    Subops:
      - page:<chat_id>:<page>
      - info:<chat_id>:<page>:<key>
      - pun:<chat_id>:<page>:<key>:<pun>
      - del:<chat_id>:<page>:<key>
      - dur:<chat_id>:<page>
      - setm:<chat_id>:<page>:<sec>
      - setb:<chat_id>:<page>:<sec>
      - custm:<chat_id>:<page>
      - custb:<chat_id>:<page>
      - upp:<chat_id>:<page>:<min_let>:<min_pct>
    """
    subop = parts[2] if len(parts) > 2 else "page"
    try:
        page = int(parts[4]) if len(parts) > 4 else 1
    except ValueError:
        page = 1
    page = page if page in (1, 2, 3) else 1
    user_id = query.from_user.id

    if subop == "page":
        text = format_media_block_text(chat_title, settings, page=page)
        await _edit_with_style_fallback(
            query,
            text,
            lambda fallback: generate_media_block_keyboard(
                chat_id, settings, page=page, is_dm=is_dm, force_default_style=fallback
            ),
        )
        await query.answer()
        return

    if subop == "info":
        key = parts[5] if len(parts) > 5 else ""
        spec = CATEGORY_MAP.get(key)
        if not spec:
            await query.answer("Unknown media category.", show_alert=True)
            return
        r = get_category_rule(settings, key)
        pun_lbl = PUNISHMENT_LABELS.get(r["punishment"], "☑️ Off") if spec.api_supported else "⚠️ Unsupported"
        del_lbl = ("ON 🗑️" if r["delete"] else "OFF") if spec.delete_supported else "Unsupported 🚫"
        note = f"\n\nℹ️ {spec.limitation_note}" if spec.limitation_note else ""
        alert_text = (
            f"{spec.icon} {spec.label}\n"
            f"{spec.description}\n\n"
            f"Punishment: {pun_lbl}\n"
            f"Delete Message: {del_lbl}"
            f"{note}"
        )[:200]
        await query.answer(alert_text, show_alert=True)
        return

    if subop in ("pun", "del"):
        key = parts[5] if len(parts) > 5 else ""
        spec = CATEGORY_MAP.get(key)
        if not spec:
            await query.answer("Unknown media category.", show_alert=True)
            return
        if not spec.api_supported:
            await query.answer(
                f"⚠️ {spec.label} cannot be detected via Telegram Bot API.\n{spec.limitation_note}"[:200],
                show_alert=True,
            )
            return
        if subop == "del" and not spec.delete_supported:
            await query.answer("⚠️ Deletion is not supported for this category.", show_alert=True)
            return

        cur = get_category_rule(settings, key)
        old_rule = dict(cur)

        if subop == "pun":
            new_pun = parts[6] if len(parts) > 6 else "off"
            if new_pun == cur["punishment"]:
                if new_pun == "off" and cur["delete"]:
                    await query.answer(
                        f"{spec.icon} {spec.label} punishment is already ☑️ Off.\n"
                        "Tap the green 🗑️ button on the right to turn OFF deletion.",
                        show_alert=True,
                    )
                else:
                    await query.answer(f"{spec.icon} {spec.label}: already {PUNISHMENT_LABELS.get(new_pun, new_pun)}")
                return
            updated_rule = set_category_punishment(settings, key, new_pun)
            toast = f"{spec.icon} {spec.label} → {PUNISHMENT_LABELS.get(updated_rule['punishment'], updated_rule['punishment'])}"
        else:
            updated_rule = toggle_category_delete(settings, key)
            toast = f"{spec.icon} {spec.label} Delete → {'ON 🗑️' if updated_rule['delete'] else 'OFF'}"

        dot_updates: Dict[str, Any] = {
            f"media_rules.{key}": dict(updated_rule),
        }
        if spec.legacy_flag:
            dot_updates[spec.legacy_flag] = bool(settings.get(spec.legacy_flag, False))

        ok = await persist_atomic_fn(chat_id, chat_title, dot_updates, settings)
        if not ok:
            _rollback_single_category(settings, key, old_rule)
            await query.answer("❌ Failed to save setting to database. No changes were applied.", show_alert=True)
            return

        text = format_media_block_text(chat_title, settings, page=page)
        await _edit_with_style_fallback(
            query,
            text,
            lambda fallback: generate_media_block_keyboard(
                chat_id, settings, page=page, is_dm=is_dm, force_default_style=fallback
            ),
        )
        await query.answer(toast)
        return

    if subop == "scope":
        raw_target = parts[5] if len(parts) > 5 else "members"
        new_target = normalize_media_target(raw_target)
        cur_target = normalize_media_target(settings.get("media_target", "members"))
        if new_target == cur_target:
            await query.answer(f"Media Block Target: already {MEDIA_TARGET_LABELS[cur_target]}")
            return
        old_fields = {"media_target": settings.get("media_target")}
        settings["media_target"] = new_target
        ok = await persist_atomic_fn(chat_id, chat_title, {"media_target": new_target}, settings)
        if not ok:
            _rollback_fields(settings, old_fields)
            await query.answer("❌ Failed to save target scope to database.", show_alert=True)
            return
        text = format_media_block_text(chat_title, settings, page=page)
        await _edit_with_style_fallback(
            query,
            text,
            lambda fallback: generate_media_block_keyboard(
                chat_id, settings, page=page, is_dm=is_dm, force_default_style=fallback
            ),
        )
        await query.answer(f"Media Block Target → {MEDIA_TARGET_LABELS[new_target]}")
        return

    if subop == "dur":
        text = format_media_durations_text(chat_title, settings)
        await _edit_with_style_fallback(
            query,
            text,
            lambda fallback: generate_media_durations_keyboard(
                chat_id, settings, page=page, is_dm=is_dm, force_default_style=fallback
            ),
        )
        await query.answer()
        return

    if subop in ("setm", "setb"):
        try:
            sec = int(parts[5])
        except (ValueError, IndexError):
            await query.answer("Invalid duration.", show_alert=True)
            return
        field = "media_mute_duration" if subop == "setm" else "media_ban_duration"
        old_fields = {field: settings.get(field)}
        settings[field] = max(0, sec)
        ok = await persist_atomic_fn(chat_id, chat_title, {field: settings[field]}, settings)
        if not ok:
            _rollback_fields(settings, old_fields)
            await query.answer("❌ Failed to save duration to database.", show_alert=True)
            return
        text = format_media_durations_text(chat_title, settings)
        await _edit_with_style_fallback(
            query,
            text,
            lambda fallback: generate_media_durations_keyboard(
                chat_id, settings, page=page, is_dm=is_dm, force_default_style=fallback
            ),
        )
        kind = "Mute" if subop == "setm" else "Ban"
        await query.answer(f"{kind} duration set to {_fmt_duration(sec)}")
        return

    if subop == "upp":
        try:
            ml = int(parts[5])
            mp = int(parts[6])
        except (ValueError, IndexError):
            await query.answer("Invalid uppercase preset.", show_alert=True)
            return
        old_fields = {
            "uppercase_min_letters": settings.get("uppercase_min_letters"),
            "uppercase_min_percent": settings.get("uppercase_min_percent"),
        }
        settings["uppercase_min_letters"] = ml
        settings["uppercase_min_percent"] = mp
        ok = await persist_atomic_fn(
            chat_id,
            chat_title,
            {"uppercase_min_letters": ml, "uppercase_min_percent": mp},
            settings,
        )
        if not ok:
            _rollback_fields(settings, old_fields)
            await query.answer("❌ Failed to save uppercase threshold to database.", show_alert=True)
            return
        text = format_media_durations_text(chat_title, settings)
        await _edit_with_style_fallback(
            query,
            text,
            lambda fallback: generate_media_durations_keyboard(
                chat_id, settings, page=page, is_dm=is_dm, force_default_style=fallback
            ),
        )
        await query.answer(f"Uppercase trigger set to {ml}+ / {mp}%")
        return

    if subop in ("custm", "custb"):
        if not is_dm:
            await query.answer("🔒 Open Bot DM Settings (/settings in DM) to type a custom duration.", show_alert=True)
            return
        kind_key = f"mb_{subop}_{page}"
        pending_input_map[user_id] = (chat_id, kind_key)
        kind_lbl = "🔇 Mute" if subop == "custm" else "🚷 Ban"
        cur_sec = int(
            settings.get(
                "media_mute_duration" if subop == "custm" else "media_ban_duration",
                DEFAULT_MUTE_DURATION_SEC if subop == "custm" else DEFAULT_BAN_DURATION_SEC,
            )
        )
        cur_long = _fmt_duration_long(cur_sec)
        prompt_text = (
            f"<b>{html.escape(chat_title)}</b>\n"
            f"Send now the duration of the chosen punishment\n"
            f"<b>({kind_lbl})</b>\n\n"
            "<b>Minimum:</b> <code>30 seconds</code>\n"
            "<b>Maximum:</b> <code>365 days</code>\n\n"
            "<b>Example of format:</b> <code>3 month 2 days 12 hours 4 minutes 34 seconds</code>\n\n"
            f"<b>Current duration:</b> <code>{cur_long}</code>"
        )
        prefix = "dm:" if is_dm else "set:"
        await _edit_with_style_fallback(
            query,
            prompt_text,
            lambda fallback: InlineKeyboardMarkup(
                inline_keyboard=[
                    [_make_btn("❌ Cancel", f"{prefix}mb:durcancel:{chat_id}:{page}", force_default_style=fallback)]
                ]
            ),
        )
        await query.answer()
        return

    if subop == "durcancel":
        pending_input_map.pop(user_id, None)
        text = format_media_durations_text(chat_title, settings)
        await _edit_with_style_fallback(
            query,
            text,
            lambda fallback: generate_media_durations_keyboard(
                chat_id, settings, page=page, is_dm=is_dm, force_default_style=fallback
            ),
        )
        await query.answer("Cancelled.")
        return

    await query.answer()


async def handle_media_block_dm_input(
    message: Message,
    bot: Bot,
    chat_id: int,
    subname: str,
    settings: Dict[str, Any],
    chat_title: str,
    pending_input_map: Dict[int, Tuple[int, str]],
    persist_atomic_fn: Callable[[int, str, Dict[str, Any], Dict[str, Any]], Awaitable[bool]],
    dm_sender: Callable[..., Awaitable[Any]],
    duration_parser: Callable[[str], Optional[int]],
) -> bool:
    """
    Processes custom mute/ban duration DM text inputs for `mb_custm_<page>` / `mb_custb_<page>`.
    Returns True if handled.
    """
    if not subname.startswith("mb_cust"):
        return False

    user_id = message.from_user.id
    parts = subname.split("_")
    op = parts[1] if len(parts) > 1 else "custm"
    try:
        page = int(parts[2]) if len(parts) > 2 else 1
    except ValueError:
        page = 1
    page = page if page in (1, 2, 3) else 1

    raw = (message.text or "").strip()
    parsed = duration_parser(raw)
    if parsed is None:
        pending_input_map[user_id] = (chat_id, subname)
        cancel_kb = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="❌ Cancel", callback_data=f"dm:mb:durcancel:{chat_id}:{page}")]]
        )
        await dm_sender(
            bot,
            user_id,
            "❌ <b>Invalid duration!</b>\n\n"
            "<b>Minimum:</b> <code>30 seconds</code>\n"
            "<b>Maximum:</b> <code>365 days</code>\n\n"
            "<b>Example of format:</b> <code>3 month 2 days 12 hours 4 minutes 34 seconds</code>\n"
            "<i>Or send <code>0</code> / <code>off</code> for Permanent.</i>",
            reply_markup=cancel_kb,
        )
        return True

    field = "media_mute_duration" if op == "custm" else "media_ban_duration"
    old_fields = {field: settings.get(field)}
    settings[field] = parsed
    ok = await persist_atomic_fn(chat_id, chat_title, {field: parsed}, settings)
    if not ok:
        _rollback_fields(settings, old_fields)
        await dm_sender(bot, user_id, "❌ <b>Database error!</b> Could not save duration. Please retry.")
        return True

    text = format_media_durations_text(chat_title, settings)
    kb = generate_media_durations_keyboard(chat_id, settings, page=page, is_dm=True)
    await dm_sender(bot, user_id, text, reply_markup=kb)
    return True
