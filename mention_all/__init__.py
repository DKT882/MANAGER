"""
Advanced MTProto Mention-All Package for MANAGER Telegram Bot.
Provides bot-authenticated Telethon MTProto client management,
incremental emoji-mention batch execution, and persistent UTC scheduling.
"""

from .mtproto_client import MTProtoBotClient, redact_secrets
from .engine import (
    DEFAULT_MENTION_EMOJI,
    RANDOM_EMOJI_MODE,
    RANDOM_MENTION_EMOJI_POOL,
    MentionAllManager,
    MentionMemberTarget,
    MentionOperationState,
    build_batch_message,
    convert_aiogram_entities_to_telethon,
    extract_trigger_and_announcement,
    parse_html_for_telethon,
    utf16_len,
    validate_mention_emoji,
)
from .scheduler import (
    MentionScheduler,
    format_display_timestamp,
    format_schedule_interval,
    parse_mention_schedule_duration,
)

__all__ = [
    "MTProtoBotClient",
    "redact_secrets",
    "DEFAULT_MENTION_EMOJI",
    "RANDOM_EMOJI_MODE",
    "RANDOM_MENTION_EMOJI_POOL",
    "MentionAllManager",
    "MentionMemberTarget",
    "MentionOperationState",
    "build_batch_message",
    "convert_aiogram_entities_to_telethon",
    "extract_trigger_and_announcement",
    "parse_html_for_telethon",
    "utf16_len",
    "validate_mention_emoji",
    "MentionScheduler",
    "format_display_timestamp",
    "format_schedule_interval",
    "parse_mention_schedule_duration",
]
