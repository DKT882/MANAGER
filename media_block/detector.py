"""
Unified High-Speed Bot API Content Classification Engine for Media Block.
Inspects each Telegram Message once using official metadata without media downloads.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from aiogram.types import Message


def inspect_uppercase(
    text: Optional[str],
    min_letters: int = 8,
    min_percent: int = 70,
) -> bool:
    """
    Detects excessive Unicode uppercase text while ignoring numbers, punctuation,
    whitespace, emojis, and caseless scripts, and avoiding short abbreviations (OK, USA, AI).
    """
    if not text or len(text) < min_letters:
        return False
    upper_count = 0
    total_cased = 0
    for ch in text:
        low = ch.lower()
        upp = ch.upper()
        if low != upp:
            total_cased += 1
            if ch == upp:
                upper_count += 1
    if total_cased < min_letters:
        return False
    return (upper_count * 100) >= (total_cased * min_percent)


def _has_widget_markup(message: Message) -> bool:
    if getattr(message, "web_app_data", None) is not None or bool(getattr(message, "connected_website", None)):
        return True
    rm = getattr(message, "reply_markup", None)
    rows = getattr(rm, "inline_keyboard", None) if rm is not None else None
    if not rows:
        return False
    for row in rows:
        for btn in row:
            if getattr(btn, "web_app", None) is not None or getattr(btn, "login_url", None) is not None:
                return True
    return False


def classify_message_categories(
    message: Message,
    settings: Optional[Dict[str, Any]] = None,
) -> List[str]:
    """
    Inspects an incoming/edited Telegram Message in a single O(1)+entities pass and
    returns normalized matching Media Block category keys from the 29-category catalog.
    """
    matched: List[str] = []

    # ---------------- Page 1: Advanced / Risky Content ----------------
    fwd_origin = getattr(message, "forward_origin", None)
    if (
        getattr(message, "story", None) is not None
        or getattr(message, "reply_to_story", None) is not None
        or getattr(fwd_origin, "type", None) == "story"
    ):
        matched.append("story")

    if _has_widget_markup(message):
        matched.append("widget")

    if (
        getattr(message, "guest_bot_caller_user", None) is not None
        or getattr(message, "guest_bot_caller_chat", None) is not None
        or bool(getattr(message, "guest_query_id", None))
    ):
        matched.append("guest_bot")

    if getattr(message, "via_bot", None) is not None:
        matched.append("inline_bot")

    if any(
        getattr(message, f, None) is not None
        for f in ("giveaway", "giveaway_winners", "giveaway_created", "giveaway_completed")
    ):
        matched.append("giveaway")

    if getattr(message, "contact", None) is not None:
        matched.append("contacts")

    if getattr(message, "location", None) is not None or getattr(message, "venue", None) is not None:
        matched.append("location")

    if (
        getattr(message, "invoice", None) is not None
        or getattr(message, "successful_payment", None) is not None
        or getattr(message, "refunded_payment", None) is not None
        or getattr(message, "paid_media", None) is not None
        or bool(getattr(message, "is_paid_post", False))
        or getattr(message, "paid_message_price_changed", None) is not None
        or (getattr(message, "paid_star_count", 0) or 0) > 0
    ):
        matched.append("payments")

    if getattr(message, "rich_message", None) is not None:
        matched.append("rich_msg")

    # ---------------- Page 2: Standard Media ----------------
    has_mg = bool(getattr(message, "media_group_id", None))
    has_live_photo = getattr(message, "live_photo", None) is not None
    has_anim = getattr(message, "animation", None) is not None
    has_video = getattr(message, "video", None) is not None
    has_audio = getattr(message, "audio", None) is not None
    has_voice = getattr(message, "voice", None) is not None
    has_doc = getattr(message, "document", None) is not None
    has_vnote = getattr(message, "video_note", None) is not None
    sticker_obj = getattr(message, "sticker", None)

    if has_mg:
        matched.append("album")
    if has_live_photo:
        matched.append("live_photo")
    if getattr(message, "photo", None) and not has_mg and not has_live_photo:
        matched.append("photo")
    if has_video and not has_live_photo and not has_anim and not has_vnote:
        matched.append("video")
    if has_anim:
        matched.append("gif")

    if sticker_obj is not None:
        if bool(getattr(sticker_obj, "is_animated", False)) or bool(getattr(sticker_obj, "is_video", False)):
            matched.append("anim_stickers")
        else:
            matched.append("sticker")

    if has_doc and not has_anim and not has_video and not has_audio and not has_voice and sticker_obj is None:
        matched.append("file")
    if has_voice:
        matched.append("voice")
    if has_audio:
        matched.append("audio")

    # ---------------- Page 3: Special Content & Text Formatting ----------------
    if has_vnote:
        matched.append("round_video")
    if getattr(message, "dice", None) is not None:
        matched.append("anim_games")

    # Note: anim_emoji is intentionally NOT guessed from plain Unicode emoji text (Telegram Bot API limitation)

    if getattr(message, "poll", None) is not None:
        matched.append("polls")
    if getattr(message, "checklist", None) is not None:
        matched.append("checklist")
    if getattr(message, "game", None) is not None:
        matched.append("games")
    if bool(getattr(message, "has_media_spoiler", False)):
        matched.append("spoiler_media")

    # Single combined pass over entities + caption_entities
    ents = list(getattr(message, "entities", None) or ()) + list(getattr(message, "caption_entities", None) or ())
    if ents:
        found_custom_emoji = False
        found_spoiler = False
        for e in ents:
            etype = getattr(e, "type", None)
            etype_s = getattr(etype, "value", etype)
            if etype_s == "custom_emoji":
                found_custom_emoji = True
            elif etype_s == "spoiler":
                found_spoiler = True
            if found_custom_emoji and found_spoiler:
                break
        if found_custom_emoji:
            matched.append("prem_emoji")
        if found_spoiler:
            matched.append("spoiler")

    # Only run Unicode uppercase scan if uppercase rule is enabled (or settings omitted for pure inspection)
    check_upper = True
    min_let = 8
    min_pct = 70
    if settings is not None:
        min_let = max(2, int(settings.get("uppercase_min_letters", 8) or 8))
        min_pct = max(10, min(100, int(settings.get("uppercase_min_percent", 70) or 70)))
        rules = settings.get("media_rules") or {}
        u_rule = rules.get("uppercase") if isinstance(rules, dict) else None
        check_upper = bool(
            isinstance(u_rule, dict) and (u_rule.get("punishment", "off") != "off" or u_rule.get("delete", False))
        )
    if check_upper:
        txt = getattr(message, "text", None) or getattr(message, "caption", None)
        if inspect_uppercase(txt, min_letters=min_let, min_percent=min_pct):
            matched.append("uppercase")

    return matched
