"""
Independent & Combined Violation Punishment Resolution for Profile Checks.
Maps all 9 punishment actions cleanly and resolves simultaneous Bio Links +
Connected Channel violations without duplicate deletions, warnings, or conflicts.
"""

from __future__ import annotations

from typing import Tuple

PUNISHMENT_CHOICES: Tuple[str, ...] = (
    "none",
    "delete",
    "warn",
    "delete_warn",
    "mute",
    "delete_mute",
    "kick",
    "ban",
    "delete_ban",
)

PUNISHMENT_LABELS = {
    "none": "None",
    "delete": "Delete Message",
    "warn": "Warn",
    "delete_warn": "Delete Message + Warn",
    "mute": "Mute",
    "delete_mute": "Delete Message + Mute",
    "kick": "Kick",
    "ban": "Ban",
    "delete_ban": "Delete Message + Ban",
}

TIMED_PUNISHMENTS = frozenset({"mute", "delete_mute", "ban", "delete_ban"})

# (delete_message, base_penalty, base_strength_rank)
_PUNISHMENT_SPEC = {
    "none": (False, "none", 0),
    "delete": (True, "none", 0),
    "warn": (False, "warn", 1),
    "delete_warn": (True, "warn", 1),
    "mute": (False, "mute", 2),
    "delete_mute": (True, "mute", 2),
    "kick": (False, "kick", 3),
    "ban": (False, "ban", 4),
    "delete_ban": (True, "ban", 4),
}


def normalize_punishment_action(action: str, default: str = "delete_warn") -> str:
    cleaned = (action or "").strip().lower()
    if cleaned in _PUNISHMENT_SPEC:
        return cleaned
    return default


def is_timed_punishment(action: str) -> bool:
    return normalize_punishment_action(action) in TIMED_PUNISHMENTS


def format_punishment_summary(action: str, duration_sec: int, format_duration_fn) -> str:
    norm = normalize_punishment_action(action)
    label = PUNISHMENT_LABELS.get(norm, norm)
    if norm in TIMED_PUNISHMENTS:
        return f"{label} ({format_duration_fn(duration_sec)})"
    return label


def resolve_combined_profile_punishment(
    bio_violated: bool,
    bio_action: str,
    bio_duration: int,
    chan_violated: bool,
    chan_action: str,
    chan_duration: int,
) -> Tuple[bool, str, int, str]:
    """
    Resolves single or simultaneous profile violations cleanly.
    Returns (should_delete_msg, base_penalty, duration_seconds, combined_reason).
    - Never deletes twice.
    - Never issues duplicate warnings.
    - Applies the strongest applicable configured punishment.
    - Includes both reasons in the moderation record when both checks trigger.
    """
    reasons = []
    specs = []

    if bio_violated:
        b_act = normalize_punishment_action(bio_action, "none")
        b_del, b_base, b_rank = _PUNISHMENT_SPEC[b_act]
        reasons.append("Bio Links Policy Violation")
        specs.append((b_del, b_base, b_rank, max(0, int(bio_duration or 0))))

    if chan_violated:
        c_act = normalize_punishment_action(chan_action, "none")
        c_del, c_base, c_rank = _PUNISHMENT_SPEC[c_act]
        reasons.append("Connected Channel Policy Violation")
        specs.append((c_del, c_base, c_rank, max(0, int(chan_duration or 0))))

    if not specs:
        return False, "none", 0, ""

    should_delete = any(sp[0] for sp in specs)

    # Select strongest base penalty (rank: none=0 < warn=1 < mute=2 < kick=3 < ban=4)
    strongest_rank = max(sp[2] for sp in specs)
    top_specs = [sp for sp in specs if sp[2] == strongest_rank]
    chosen_base = top_specs[0][1]

    # When tied at same timed penalty level, pick longest duration (0 = Permanent > finite)
    durations = [sp[3] for sp in top_specs]
    if chosen_base in ("mute", "ban"):
        chosen_dur = 0 if 0 in durations else max(durations)
    else:
        chosen_dur = 0

    reason_text = " + ".join(reasons)
    return should_delete, chosen_base, chosen_dur, reason_text
