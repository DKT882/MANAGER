"""
Advanced 29-Category Media Block System for Manager Bot.
Provides unified Bot API message classification, album/edit deduplication,
overlapping punishment resolution, 3-page styled inline UI, and duration presets.
"""

from .catalog import (
    ALL_CATEGORIES,
    CATEGORY_MAP,
    DEFAULT_MUTE_DURATION_SEC,
    DEFAULT_BAN_DURATION_SEC,
    LEGACY_FLAG_TO_CATEGORY,
    MEDIA_BAN_DURATION_PRESETS,
    MEDIA_MUTE_DURATION_PRESETS,
    PAGE_CATEGORIES,
    PUNISHMENT_LABELS,
    PUNISHMENT_ORDER,
    PUNISHMENT_RANK,
    MediaCategorySpec,
    compute_telegram_until_date,
    get_category_rule,
    get_normalized_media_rules,
    has_any_active_media_rule,
    migrate_legacy_media_settings,
    normalize_punishment,
    set_category_punishment,
    toggle_category_delete,
)
from .detector import classify_message_categories, inspect_uppercase, is_single_unicode_emoji
from .enforcement import (
    AlbumModerationCoordinator,
    evaluate_and_enforce_media_block,
    resolve_overlapping_rules,
)
from .ui import (
    format_media_block_text,
    format_media_durations_text,
    generate_media_block_keyboard,
    generate_media_durations_keyboard,
    handle_media_block_callback,
    handle_media_block_dm_input,
)

__all__ = [
    "ALL_CATEGORIES",
    "CATEGORY_MAP",
    "DEFAULT_BAN_DURATION_SEC",
    "DEFAULT_MUTE_DURATION_SEC",
    "LEGACY_FLAG_TO_CATEGORY",
    "MEDIA_BAN_DURATION_PRESETS",
    "MEDIA_MUTE_DURATION_PRESETS",
    "PAGE_CATEGORIES",
    "PUNISHMENT_LABELS",
    "PUNISHMENT_ORDER",
    "PUNISHMENT_RANK",
    "MediaCategorySpec",
    "AlbumModerationCoordinator",
    "classify_message_categories",
    "compute_telegram_until_date",
    "evaluate_and_enforce_media_block",
    "is_single_unicode_emoji",
    "format_media_block_text",
    "format_media_durations_text",
    "generate_media_block_keyboard",
    "generate_media_durations_keyboard",
    "get_category_rule",
    "get_normalized_media_rules",
    "handle_media_block_callback",
    "handle_media_block_dm_input",
    "has_any_active_media_rule",
    "inspect_uppercase",
    "migrate_legacy_media_settings",
    "normalize_punishment",
    "resolve_overlapping_rules",
    "set_category_punishment",
    "toggle_category_delete",
]
