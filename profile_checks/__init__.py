"""
Advanced Member Profile Checks & Centralized Administrator Access Control Package.
Provides MTProto-backed Bio Links & Connected Channel detection,
bounded TTL profile caching with in-flight deduplication,
independent punishment resolution, and centralized group authorization.
"""

from .detector import (
    KNOWN_PUBLIC_TLDS,
    ProfileInspectionService,
    ProfileSnapshot,
    extract_bio_links,
)
from .punishments import (
    PUNISHMENT_CHOICES,
    PUNISHMENT_LABELS,
    TIMED_PUNISHMENTS,
    format_punishment_summary,
    is_timed_punishment,
    normalize_punishment_action,
    resolve_combined_profile_punishment,
)
from .auth import AuthorizationService

__all__ = [
    "KNOWN_PUBLIC_TLDS",
    "ProfileInspectionService",
    "ProfileSnapshot",
    "extract_bio_links",
    "PUNISHMENT_CHOICES",
    "PUNISHMENT_LABELS",
    "TIMED_PUNISHMENTS",
    "format_punishment_summary",
    "is_timed_punishment",
    "normalize_punishment_action",
    "resolve_combined_profile_punishment",
    "AuthorizationService",
]
