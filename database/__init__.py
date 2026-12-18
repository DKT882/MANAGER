"""
Database package for High-Speed Telegram Admin Engine.
Enterprise-grade asynchronous MongoDB layer using Motor and Pydantic v2.
"""

for _mod_name in ("pydantic.types", "pydantic", "pydantic.fields", "annotated_types"):
    try:
        _mod = __import__(_mod_name, fromlist=["FailFast"])
        _ff = getattr(_mod, "FailFast", None)
        if _ff is not None and getattr(_ff, "__hash__", None) is None:
            _ff.__hash__ = lambda self: hash((type(self), getattr(self, "fail_fast", True)))
    except Exception:
        pass

from .connection import MongoDBManager, get_db
from .models import (
    AntiFloodSettings,
    AuthorizedAdminModel,
    ChatSettingsModel,
    LinkRestrictionSettings,
    MediaRestrictionSettings,
    MentionScheduleModel,
    ModerationAuditLogModel,
    ProfileExemptionModel,
    ReportRecordModel,
    UserWarningsModel,
    WarnSettings,
    AcceptedMemberModel,
)
from .service import DatabaseService

__all__ = [
    "MongoDBManager",
    "get_db",
    "DatabaseService",
    "ChatSettingsModel",
    "MediaRestrictionSettings",
    "LinkRestrictionSettings",
    "AntiFloodSettings",
    "WarnSettings",
    "UserWarningsModel",
    "ModerationAuditLogModel",
    "ReportRecordModel",
    "AcceptedMemberModel",
    "MentionScheduleModel",
    "ProfileExemptionModel",
    "AuthorizedAdminModel",
]
