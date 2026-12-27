"""
Unified High-Speed Bot API Content Classification Engine for Media Block.
Inspects each Telegram Message once using official metadata without media downloads.
"""

from __future__ import annotations

from typing import Any, Dict, FrozenSet, List, Optional

from aiogram.types import Message

# BMP codepoints with default Unicode Emoji_Presentation=Yes (require no \uFE0F)
_BMP_DEFAULT_EMOJI: FrozenSet[int] = frozenset({
    0x231A, 0x231B, 0x23E9, 0x23EA, 0x23EB, 0x23EC, 0x23F0, 0x23F3,
    0x25FD, 0x25FE, 0x2614, 0x2615,
    *range(0x2648, 0x2654),
    0x267F, 0x2693, 0x26A1, 0x26AA, 0x26AB, 0x26BD, 0x26BE,
    0x26C4, 0x26C5, 0x26CE, 0x26D4, 0x26EA, 0x26F2, 0x26F3, 0x26F5, 0x26FA, 0x26FD,
    0x2705, 0x270A, 0x270B, 0x2728, 0x274C, 0x274E, 0x2753, 0x2754, 0x2755, 0x2757,
    0x2795, 0x2796, 0x2797, 0x27B0, 0x27BF,
    0x2B1B, 0x2B1C, 0x2B50, 0x2B55,
})

# High-plane single emoji codepoint blocks (excluding Regional Indicators 0x1F1E6..0x1F1FF handled as pairs)
def _is_high_plane_emoji(cp: int) -> bool:
    return (
        cp == 0x1F004
        or cp == 0x1F0CF
        or (0x1F170 <= cp <= 0x1F19A)
        or (0x1F201 <= cp <= 0x1F251)
        or (0x1F300 <= cp <= 0x1F6FF)
        or (0x1F7E0 <= cp <= 0x1F7EB)
        or cp == 0x1F7F0
        or (0x1F900 <= cp <= 0x1FAFF)
    )


def _is_bmp_vs16_emoji(cp: int) -> bool:
    return (
        cp in (0x00A9, 0x00AE, 0x203C, 0x2049, 0x2122, 0x2139, 0x24C2, 0x2934, 0x2935, 0x3030, 0x303D, 0x3297, 0x3299)
        or (0x2194 <= cp <= 0x21AA)
        or (0x231A <= cp <= 0x23FA)
        or (0x25AA <= cp <= 0x25FE)
        or (0x2600 <= cp <= 0x27BF)
        or (0x2B05 <= cp <= 0x2B55)
    )


def _consume_single_emoji_atom(s: str, idx: int) -> int:
    """Consumes one base emoji atom (+ optional VS16 + optional Fitzpatrick skin tone). Returns next index or -1."""
    n = len(s)
    if idx >= n:
        return -1
    cp = ord(s[idx])

    if _is_high_plane_emoji(cp):
        j = idx + 1
        if j < n and ord(s[j]) == 0xFE0F:
            j += 1
        if j < n and (0x1F3FB <= ord(s[j]) <= 0x1F3FF):
            j += 1
        return j

    if cp in _BMP_DEFAULT_EMOJI:
        j = idx + 1
        if j < n and ord(s[j]) == 0xFE0F:
            j += 1
        if j < n and (0x1F3FB <= ord(s[j]) <= 0x1F3FF):
            j += 1
        return j

    if _is_bmp_vs16_emoji(cp) and (idx + 1) < n and ord(s[idx + 1]) == 0xFE0F:
        j = idx + 2
        if j < n and (0x1F3FB <= ord(s[j]) <= 0x1F3FF):
            j += 1
        return j

    return -1


def is_single_unicode_emoji(text: Optional[str]) -> bool:
    """
    Returns True ONLY when text consists of exactly ONE standalone Unicode emoji grapheme
    (supporting skin-tone modifiers, country flags, keycaps, subdivision flags, and ZWJ sequences),
    with no extra text, numbers, symbols, whitespace inside, or multiple emojis.
    """
    if not text:
        return False
    s = text.strip()
    n = len(s)
    if n == 0 or n > 24 or any(ch.isspace() for ch in s):
        return False

    cp0 = ord(s[0])

    # 1. Country / Regional Flag pair (exact length 2 regional indicators)
    if 0x1F1E6 <= cp0 <= 0x1F1FF:
        return n == 2 and (0x1F1E6 <= ord(s[1]) <= 0x1F1FF)

    # 2. Keycap sequence: [0-9#*] + optional \uFE0F + \u20E3
    if s[0] in "0123456789#*":
        if n == 2 and ord(s[1]) == 0x20E3:
            return True
        if n == 3 and ord(s[1]) == 0xFE0F and ord(s[2]) == 0x20E3:
            return True
        return False

    # 3. Subdivision flag sequence: 🏴 + tag chars + cancel tag (\U000E007F)
    if cp0 == 0x1F3F4 and n >= 3 and ord(s[-1]) == 0xE007F:
        return all(0xE0020 <= ord(ch) <= 0xE007E for ch in s[1:-1])

    # 4. Single emoji grapheme (+ optional ZWJ-linked emoji atoms)
    i = _consume_single_emoji_atom(s, 0)
    if i < 0:
        return False
    while i < n:
        if ord(s[i]) != 0x200D:
            return False
        next_idx = _consume_single_emoji_atom(s, i + 1)
        if next_idx < 0:
            return False
        i = next_idx
    return True


def _is_standalone_single_emoji_message(message: Message) -> bool:
    if getattr(message, "caption", None):
        return False
    txt = getattr(message, "text", None)
    if not txt:
        return False
    for attr in (
        "photo", "video", "animation", "sticker", "document", "voice", "audio",
        "video_note", "dice", "poll", "checklist", "game", "contact", "location",
        "venue", "story", "reply_to_story", "live_photo", "invoice",
        "successful_payment", "giveaway", "rich_message", "web_app_data", "paid_media",
    ):
        if getattr(message, attr, None) is not None:
            return False
    for ent in getattr(message, "entities", None) or ():
        etype = getattr(ent, "type", None)
        etype_s = getattr(etype, "value", etype)
        if etype_s in ("custom_emoji", "url", "text_link", "bot_command", "mention", "hashtag", "cashtag", "email", "phone_number", "text_mention"):
            return False
    return is_single_unicode_emoji(txt)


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

    # Standalone single Unicode emoji (enlarged & animated natively by Telegram clients)
    if _is_standalone_single_emoji_message(message):
        matched.append("anim_emoji")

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
