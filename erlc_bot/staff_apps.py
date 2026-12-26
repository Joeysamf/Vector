"""Staff Operations Upgrades: Staff Applications, Unified Staff Profile,
Weekly Auto-Quota Digest, and Infraction Expiry & Strike Escalation.
"""

from __future__ import annotations

import hmac
import html
import json
import logging
import re
import sqlite3
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import discord
from aiohttp import web
from discord import app_commands, ui

from erlc_bot.config import GuildConfig, guild_embed_colour, resolve_embed_colour
from erlc_bot.emojis import em
from erlc_bot.permissions import is_erlc_admin, is_erlc_mod
from erlc_bot.staff_management import is_staff_mod_manager
from erlc_bot.staff_shifts import (
    DEFAULT_SHIFT_QUOTA_MINUTES,
    QUOTA_WINDOW_SECONDS,
    format_duration_human,
)
from erlc_bot.transcripts import get_dashboard_base_url
from erlc_bot.utils import (
    is_bot_owner,
    resolve_log_channel,
    resolve_text_channel,
    safe_http_url,
)

if TYPE_CHECKING:
    from erlc_bot.dashboard import DashboardSession, TicketDashboardServer
    from erlc_bot.database import BotDatabase
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

# Colours
APP_PENDING_COLOUR = discord.Colour.from_rgb(88, 101, 242)
APP_INTERVIEW_COLOUR = discord.Colour.from_rgb(241, 196, 15)
APP_ACCEPTED_COLOUR = discord.Colour.from_rgb(46, 204, 113)
APP_DENIED_COLOUR = discord.Colour.from_rgb(237, 66, 69)
ESCALATION_ALERT_COLOUR = discord.Colour.from_rgb(231, 76, 60)

APP_STATUS_COLOURS: dict[str, discord.Colour] = {
    "pending": APP_PENDING_COLOUR,
    "interview": APP_INTERVIEW_COLOUR,
    "accepted": APP_ACCEPTED_COLOUR,
    "denied": APP_DENIED_COLOUR,
}

APP_STATUS_BADGES: dict[str, str] = {
    "pending": "⏳ Pending Review",
    "interview": "💬 Interview Stage",
    "accepted": "✅ Accepted",
    "denied": "❌ Denied",
}

MAX_QUESTIONS_PER_FORM = 20
MAX_MODAL_QUESTIONS = 5
MAX_ANSWER_LENGTH = 1000
MAX_REVIEW_NOTE_LENGTH = 500
DEFAULT_LOA_DURATION_SECONDS = 7 * 24 * 60 * 60

DEFAULT_SUBMISSION_MESSAGE = (
    "Your response has been recorded and is under review by application reviewers."
)
DEFAULT_FORM_ACCENT_COLOR = "#10b981"
_HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

VALID_FORM_TYPES: tuple[str, ...] = ("application", "form", "ban_appeal")
FORM_TYPE_LABELS: dict[str, str] = {
    "application": "Application",
    "form": "Form",
    "ban_appeal": "ER:LC Ban Appeal",
}

VALID_QUESTION_TYPES: tuple[str, ...] = (
    "short_text",
    "paragraph",
    "number",
    "multiple_choice",
    "checkbox",
    "dropdown",
    "linear_scale",
    "date",
    "time",
)
QUESTION_TYPE_LABELS: dict[str, str] = {
    "short_text": "Short Text",
    "paragraph": "Paragraph",
    "number": "Number",
    "multiple_choice": "Multiple Choice",
    "checkbox": "Checkbox",
    "dropdown": "Dropdown",
    "linear_scale": "Linear Scale",
    "date": "Date",
    "time": "Time",
}

_DURATION_TOKEN_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(months?|mos?|weeks?|wks?|w|days?|d|hours?|hrs?|h)\b",
    re.IGNORECASE,
)
_ISO_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")

__all__ = [
    "APP_ACCEPTED_COLOUR",
    "APP_DENIED_COLOUR",
    "APP_INTERVIEW_COLOUR",
    "APP_PENDING_COLOUR",
    "ApplicationDecisionModal",
    "ApplicationReviewActionButton",
    "ApplicationReviewView",
    "ApplicationSubmitModal",
    "DEFAULT_FORM_ACCENT_COLOR",
    "DEFAULT_SUBMISSION_MESSAGE",
    "ESCALATION_ALERT_COLOUR",
    "FORM_TYPE_LABELS",
    "QUESTION_TYPE_LABELS",
    "STAFF_OPS_DYNAMIC_ITEMS",
    "StaffOpsStore",
    "VALID_FORM_TYPES",
    "VALID_QUESTION_TYPES",
    "apply_submission_decision",
    "attach_shift_digest_command",
    "attach_staff_profile_command",
    "build_application_review_embed",
    "build_application_review_view",
    "build_applications_group",
    "build_apply_command",
    "build_staff_profile_embed",
    "build_weekly_quota_digest_embed",
    "count_active_infractions",
    "create_infraction_with_expiry",
    "ensure_app_forms_columns",
    "ensure_infraction_expiry_column",
    "estimate_loa_end_ts",
    "extract_question_titles",
    "get_staff_ops_store",
    "init_staff_ops_tables",
    "is_infraction_active",
    "is_loa_overlapping_window",
    "iso_week_key",
    "list_active_infractions",
    "maybe_post_strike_escalation",
    "normalize_form_settings",
    "normalize_question_items",
    "post_application_review_card",
    "register_staff_apps_commands",
    "register_staff_apps_routes",
    "run_manual_quota_digest",
    "run_weekly_quota_digest_tick",
]


# ----------------------------------------------------------------------
# Internal formatting & permission helpers
# ----------------------------------------------------------------------


def _truncate(text: str, limit: int) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return f"{cleaned[: max(1, limit - 3)].rstrip()}..."


def _format_joined_lines(lines: list[str], *, limit: int = 1024) -> str:
    if not lines:
        return "None"
    kept: list[str] = []
    total = 0
    for idx, line in enumerate(lines):
        remaining = len(lines) - idx
        suffix = f"\n...and {remaining} more"
        add_len = len(line) + (1 if kept else 0)
        if total + add_len > limit:
            if not kept:
                return _truncate(line, limit)
            if total + len(suffix) <= limit:
                kept.append(f"...and {remaining} more")
            else:
                while (
                    kept
                    and sum(len(x) for x in kept) + len(kept) + len(suffix) > limit
                ):
                    kept.pop()
                    remaining += 1
                    suffix = f"\n...and {remaining} more"
                if kept:
                    kept.append(f"...and {remaining} more")
                else:
                    return _truncate(line, limit)
            break
        kept.append(line)
        total += add_len
    return "\n".join(kept)


def _is_voided_record(record: dict[str, Any]) -> bool:
    if bool(record.get("voided")):
        return True
    if record.get("voided_at") is not None:
        return True
    if record.get("voided_by") is not None:
        return True
    return False


def _can_review_applications(
    member: object, config: GuildConfig | None, bot: Any = None
) -> bool:
    if is_staff_mod_manager(member, config, bot=bot):
        return True
    if is_erlc_admin(member, config, bot=bot):
        return True
    return False


def _is_any_staff(
    member: object, config: GuildConfig | None, bot: Any = None
) -> bool:
    if is_staff_mod_manager(member, config, bot=bot):
        return True
    if is_erlc_mod(member, config, bot=bot):
        return True
    if config is not None and isinstance(member, discord.Member):
        return bool(config.is_authorized(member))
    return False


def _resolve_avatar_url(user: object) -> str | None:
    avatar = getattr(user, "display_avatar", None)
    url = getattr(avatar, "url", None)
    if url:
        return safe_http_url(str(url))
    return None


def _resolve_guild_icon_url(guild: discord.Guild | None) -> str | None:
    if guild is None:
        return None
    icon = getattr(guild, "icon", None)
    url = getattr(icon, "url", None)
    if url:
        return safe_http_url(str(url))
    return None


def _parse_int_id(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned.isdigit():
            return int(cleaned)
    return None


def _extract_id_set(value: object) -> set[int]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return set()
    return {
        item for item in value if isinstance(item, int) and not isinstance(item, bool)
    }


def _member_role_ids(member: object) -> set[int]:
    roles = getattr(member, "roles", None)
    if not isinstance(roles, (list, tuple, set)):
        return set()
    out: set[int] = set()
    for role in roles:
        rid = getattr(role, "id", None)
        if isinstance(rid, int) and not isinstance(rid, bool):
            out.add(rid)
    return out


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _normalize_id_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple, set)):
        return []
    seen: set[str] = set()
    out: list[str] = []
    for item in value:
        parsed = _parse_int_id(item)
        if parsed is not None:
            sid = str(parsed)
            if sid not in seen:
                seen.add(sid)
                out.append(sid)
    return out


def _normalize_accent_color(value: Any) -> str:
    if isinstance(value, str):
        cleaned = value.strip()
        if _HEX_COLOR_RE.match(cleaned):
            return cleaned.lower()
    return DEFAULT_FORM_ACCENT_COLOR


def normalize_question_items(raw: Any) -> list[dict[str, Any]]:
    """Normalize legacy ``list[str]`` or rich ``list[dict]`` into structured question dicts."""
    if not isinstance(raw, list):
        return []
    items: list[dict[str, Any]] = []
    for idx, entry in enumerate(raw):
        if len(items) >= MAX_QUESTIONS_PER_FORM:
            break
        if isinstance(entry, str):
            title = entry.strip()[:250]
            if not title:
                continue
            items.append(
                {
                    "id": f"q_{idx + 1}",
                    "title": title,
                    "description": "",
                    "type": "paragraph",
                    "required": True,
                    "options": [],
                    "scale_min": 1,
                    "scale_max": 5,
                    "scale_min_label": "",
                    "scale_max_label": "",
                }
            )
            continue
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("title") or entry.get("question") or "").strip()[:250]
        if not title:
            continue
        q_type = str(entry.get("type") or "short_text").strip().lower()
        if q_type not in VALID_QUESTION_TYPES:
            q_type = "short_text"
        qid_raw = str(entry.get("id") or f"q_{idx + 1}").strip()[:40]
        qid = qid_raw if qid_raw else f"q_{idx + 1}"
        desc = str(entry.get("description") or "").strip()[:500]
        required = bool(entry.get("required", True))
        raw_opts = entry.get("options")
        options: list[str] = []
        if isinstance(raw_opts, list):
            for opt in raw_opts:
                cleaned_opt = str(opt).strip()[:160]
                if cleaned_opt:
                    options.append(cleaned_opt)
                if len(options) >= 25:
                    break
        if q_type in {"multiple_choice", "checkbox", "dropdown"} and not options:
            options = ["Option 1"]
        try:
            scale_min = int(entry.get("scale_min", 1))
        except (TypeError, ValueError):
            scale_min = 1
        try:
            scale_max = int(entry.get("scale_max", 5))
        except (TypeError, ValueError):
            scale_max = 5
        scale_min = 0 if scale_min <= 0 else 1
        scale_max = max(2, min(10, scale_max))
        if scale_max <= scale_min:
            scale_max = max(2, scale_min + 1)
        items.append(
            {
                "id": qid,
                "title": title,
                "description": desc,
                "type": q_type,
                "required": required,
                "options": options if q_type in {"multiple_choice", "checkbox", "dropdown"} else [],
                "scale_min": scale_min,
                "scale_max": scale_max,
                "scale_min_label": str(entry.get("scale_min_label") or "").strip()[:80],
                "scale_max_label": str(entry.get("scale_max_label") or "").strip()[:80],
            }
        )
    return items


def extract_question_titles(raw: Any) -> list[str]:
    """Return plain question titles from either legacy strings or rich question items."""
    return [item["title"] for item in normalize_question_items(raw)]


def normalize_form_settings(
    raw: Any,
    *,
    form_type: str = "application",
    accepted_role_id: str | None = None,
) -> dict[str, Any]:
    """Normalize form settings JSON with safe defaults and backwards-compatible role sync."""
    src = raw if isinstance(raw, dict) else {}
    ft = form_type if form_type in VALID_FORM_TYPES else "application"

    give_approve = _normalize_id_list(src.get("give_roles_approve"))
    acc_int = _parse_int_id(accepted_role_id)
    if not give_approve and acc_int is not None and "give_roles_approve" not in src:
        give_approve = [str(acc_int)]

    try:
        cooldown_days = max(0, min(365, int(src.get("cooldown_days") or 0)))
    except (TypeError, ValueError):
        cooldown_days = 0
    try:
        min_member_age_days = max(0, min(3650, int(src.get("min_member_age_days") or 0)))
    except (TypeError, ValueError):
        min_member_age_days = 0

    raw_banner = str(src.get("banner_url") or "").strip()
    banner_url = safe_http_url(raw_banner) or "" if raw_banner else ""

    results_ch_int = _parse_int_id(src.get("results_channel_id"))
    results_channel_id = str(results_ch_int) if results_ch_int is not None else None

    raw_access = _as_dict(src.get("access"))
    general_access = str(raw_access.get("general") or "staff").strip().lower()
    if general_access not in {"restricted", "staff", "anyone_with_link"}:
        general_access = "staff"
    general_role = str(raw_access.get("general_role") or "reviewer").strip().lower()
    if general_role not in {"reviewer", "editor"}:
        general_role = "reviewer"
    shared_roles: list[dict[str, str]] = []
    seen_shared: set[str] = set()
    raw_shared = raw_access.get("shared_roles")
    if isinstance(raw_shared, list):
        for entry in raw_shared:
            if not isinstance(entry, dict):
                continue
            rid = _parse_int_id(entry.get("role_id"))
            if rid is None:
                continue
            rid_str = str(rid)
            if rid_str in seen_shared:
                continue
            seen_shared.add(rid_str)
            acc = str(entry.get("access") or "reviewer").strip().lower()
            if acc not in {"reviewer", "editor"}:
                acc = "reviewer"
            shared_roles.append({"role_id": rid_str, "access": acc})

    default_stage = ft != "form"
    return {
        "send_copy_dm": bool(src.get("send_copy_dm", False)),
        "stage_responses": bool(src.get("stage_responses", default_stage)),
        "cooldown_days": cooldown_days,
        "allow_multiple": bool(src.get("allow_multiple", False)),
        "accent_color": _normalize_accent_color(src.get("accent_color")),
        "banner_url": banner_url,
        "require_discord_member": bool(src.get("require_discord_member", True)),
        "min_member_age_days": min_member_age_days,
        "give_roles_approve": give_approve,
        "remove_roles_approve": _normalize_id_list(src.get("remove_roles_approve")),
        "give_roles_deny": _normalize_id_list(src.get("give_roles_deny")),
        "remove_roles_deny": _normalize_id_list(src.get("remove_roles_deny")),
        "required_roles": _normalize_id_list(src.get("required_roles")),
        "blacklisted_roles": _normalize_id_list(src.get("blacklisted_roles")),
        "results_channel_id": results_channel_id,
        "approved_dm": str(src.get("approved_dm") or "").strip()[:1500],
        "denied_dm": str(src.get("denied_dm") or "").strip()[:1500],
        "access": {
            "general": general_access,
            "general_role": general_role,
            "shared_roles": shared_roles,
        },
    }


def _collect_guild_channels(guild: discord.Guild) -> list[dict[str, Any]]:
    """Collect text and announcement/news channels for dropdown pickers."""
    seen: set[int] = set()
    raw_channels: list[tuple[int, int, str, dict[str, Any]]] = []

    def _add_ch(ch: Any, *, is_news: bool = False) -> None:
        cid = _parse_int_id(getattr(ch, "id", None))
        name = getattr(ch, "name", None)
        if cid is None or not name or cid in seen:
            return
        seen.add(cid)
        cat = getattr(ch, "category", None)
        cat_name = str(getattr(cat, "name", "") or "")
        cat_pos = int(getattr(cat, "position", -1) or -1) if cat is not None else -1
        pos = int(getattr(ch, "position", 0) or 0)
        ch_type = getattr(ch, "type", None)
        if ch_type == discord.ChannelType.news or str(ch_type).lower() == "news":
            is_news = True
        raw_channels.append(
            (
                cat_pos,
                pos,
                str(name).lower(),
                {
                    "id": str(cid),
                    "name": str(name),
                    "category": cat_name,
                    "is_news": is_news,
                },
            )
        )

    for ch in getattr(guild, "text_channels", None) or []:
        _add_ch(ch)
    for ch in getattr(guild, "channels", None) or []:
        ch_type = getattr(ch, "type", None)
        if ch_type in (discord.ChannelType.text, discord.ChannelType.news) or str(
            ch_type
        ).lower() in {"text", "news"}:
            _add_ch(
                ch,
                is_news=(
                    ch_type == discord.ChannelType.news
                    or str(ch_type).lower() == "news"
                ),
            )

    raw_channels.sort(key=lambda item: (item[0], item[1], item[2]))
    return [item[3] for item in raw_channels]


def _collect_guild_roles(guild: discord.Guild) -> list[dict[str, Any]]:
    """Collect real server roles (excluding @everyone), sorted by position descending."""
    guild_id_str = str(getattr(guild, "id", ""))
    items: list[tuple[int, str, dict[str, Any]]] = []
    seen: set[str] = set()
    for role in getattr(guild, "roles", None) or []:
        rid = _parse_int_id(getattr(role, "id", None))
        name = str(getattr(role, "name", "") or "")
        if rid is None or not name:
            continue
        is_default_fn = getattr(role, "is_default", None)
        if callable(is_default_fn):
            try:
                if is_default_fn():
                    continue
            except Exception:
                pass
        if name == "@everyone" or str(rid) == guild_id_str:
            continue
        rid_str = str(rid)
        if rid_str in seen:
            continue
        seen.add(rid_str)
        pos = int(getattr(role, "position", 0) or 0)
        colour = getattr(role, "colour", None)
        if colour is None:
            colour = getattr(role, "color", None)
        c_val = getattr(colour, "value", colour)
        if isinstance(c_val, int) and not isinstance(c_val, bool) and c_val > 0:
            hex_color = f"#{c_val:06x}"
        else:
            hex_color = "#99aab5"
        items.append(
            (
                -pos,
                name.lower(),
                {
                    "id": rid_str,
                    "name": name,
                    "color": hex_color,
                    "position": pos,
                },
            )
        )
    items.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in items]


# ----------------------------------------------------------------------
# 1. SQLite Schema & Store
# ----------------------------------------------------------------------


def ensure_infraction_expiry_column(conn: sqlite3.Connection) -> bool:
    """Idempotently add ``expires_at REAL`` to ``staff_infractions`` if missing.

    Returns ``True`` if the column was added, ``False`` if it already existed
    or the ``staff_infractions`` table does not exist yet.
    """
    rows = conn.execute("PRAGMA table_info(staff_infractions)").fetchall()
    if not rows:
        return False
    col_names = {
        str(r["name"]) if isinstance(r, sqlite3.Row) else str(r[1]) for r in rows
    }
    if "expires_at" in col_names:
        return False
    conn.execute("ALTER TABLE staff_infractions ADD COLUMN expires_at REAL")
    conn.commit()
    return True


def ensure_app_forms_columns(conn: sqlite3.Connection) -> list[str]:
    """Idempotently add Form Studio columns to ``app_forms`` if missing."""
    rows = conn.execute("PRAGMA table_info(app_forms)").fetchall()
    if not rows:
        return []
    col_names = {
        str(r["name"]) if isinstance(r, sqlite3.Row) else str(r[1]) for r in rows
    }
    added: list[str] = []
    migrations = (
        ("form_type", "TEXT NOT NULL DEFAULT 'application'"),
        (
            "submission_message",
            "TEXT NOT NULL DEFAULT 'Your response has been recorded and is under review by application reviewers.'",
        ),
        ("settings_json", "TEXT NOT NULL DEFAULT '{}'"),
    )
    for col, spec in migrations:
        if col not in col_names:
            conn.execute(f"ALTER TABLE app_forms ADD COLUMN {col} {spec}")
            added.append(col)
    if added:
        conn.commit()
    return added


def init_staff_ops_tables(conn: sqlite3.Connection) -> None:
    """Create Staff Operations tables and run idempotent column migrations."""
    ensure_infraction_expiry_column(conn)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS app_forms (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id TEXT NOT NULL,
            name TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            questions_json TEXT NOT NULL,
            review_channel_id TEXT,
            accepted_role_id TEXT,
            enabled INTEGER NOT NULL DEFAULT 1,
            created_at REAL NOT NULL,
            form_type TEXT NOT NULL DEFAULT 'application',
            submission_message TEXT NOT NULL DEFAULT 'Your response has been recorded and is under review by application reviewers.',
            settings_json TEXT NOT NULL DEFAULT '{}'
        );
        CREATE INDEX IF NOT EXISTS idx_app_forms_guild
            ON app_forms(guild_id, enabled);

        CREATE TABLE IF NOT EXISTS app_submissions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id TEXT NOT NULL,
            form_id INTEGER NOT NULL,
            user_id TEXT NOT NULL,
            username TEXT NOT NULL,
            answers_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            reviewer_id TEXT,
            review_note TEXT NOT NULL DEFAULT '',
            message_id TEXT,
            channel_id TEXT,
            created_at REAL NOT NULL,
            reviewed_at REAL
        );
        CREATE INDEX IF NOT EXISTS idx_app_submissions_guild
            ON app_submissions(guild_id, status, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_app_submissions_form
            ON app_submissions(form_id, created_at DESC);

        CREATE TABLE IF NOT EXISTS staff_feedback_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id TEXT NOT NULL,
            staff_id TEXT NOT NULL,
            reviewer_id TEXT NOT NULL,
            rating INTEGER NOT NULL,
            review TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_staff_feedback_guild_staff
            ON staff_feedback_records(guild_id, staff_id, created_at DESC);

        CREATE TABLE IF NOT EXISTS quota_digest_runs (
            guild_id TEXT NOT NULL,
            week_key TEXT NOT NULL,
            sent_at REAL NOT NULL,
            PRIMARY KEY (guild_id, week_key)
        );
        """
    )
    conn.commit()
    ensure_app_forms_columns(conn)


class StaffOpsStore:
    """SQLite persistence helper for Staff Applications, Feedback records, and Quota Digests."""

    def __init__(self, db: BotDatabase) -> None:
        self.db = db
        self._conn = db._conn
        self._lock = db._lock
        with self._lock:
            init_staff_ops_tables(self._conn)

    @staticmethod
    def _row_to_form(row: sqlite3.Row) -> dict[str, Any]:
        keys = set(row.keys())
        try:
            raw_questions = json.loads(row["questions_json"])
        except (TypeError, json.JSONDecodeError):
            raw_questions = []
        question_items = normalize_question_items(raw_questions)
        questions = [q["title"] for q in question_items]

        raw_type = str(row["form_type"] or "application").strip().lower() if "form_type" in keys else "application"
        form_type = raw_type if raw_type in VALID_FORM_TYPES else "application"

        sub_msg = (
            str(row["submission_message"] or "").strip()
            if "submission_message" in keys
            else ""
        ) or DEFAULT_SUBMISSION_MESSAGE

        raw_settings: Any = {}
        if "settings_json" in keys and row["settings_json"]:
            try:
                raw_settings = json.loads(row["settings_json"])
            except (TypeError, json.JSONDecodeError):
                raw_settings = {}

        acc_role = (
            str(row["accepted_role_id"])
            if row["accepted_role_id"] is not None
            else None
        )
        settings = normalize_form_settings(
            raw_settings,
            form_type=form_type,
            accepted_role_id=acc_role,
        )
        if not acc_role and settings["give_roles_approve"]:
            acc_role = settings["give_roles_approve"][0]

        return {
            "id": int(row["id"]),
            "guild_id": str(row["guild_id"]),
            "name": str(row["name"]),
            "description": str(row["description"] or ""),
            "form_type": form_type,
            "submission_message": sub_msg,
            "questions": questions,
            "question_items": question_items,
            "settings": settings,
            "review_channel_id": (
                str(row["review_channel_id"])
                if row["review_channel_id"] is not None
                else None
            ),
            "accepted_role_id": acc_role,
            "enabled": bool(row["enabled"]),
            "created_at": float(row["created_at"]),
        }

    @staticmethod
    def _row_to_submission(row: sqlite3.Row) -> dict[str, Any]:
        try:
            answers = json.loads(row["answers_json"])
        except (TypeError, json.JSONDecodeError):
            answers = []
        return {
            "id": int(row["id"]),
            "guild_id": str(row["guild_id"]),
            "form_id": int(row["form_id"]),
            "user_id": str(row["user_id"]),
            "username": str(row["username"]),
            "answers": answers if isinstance(answers, (list, dict)) else [],
            "status": str(row["status"] or "pending"),
            "reviewer_id": (
                str(row["reviewer_id"]) if row["reviewer_id"] is not None else None
            ),
            "review_note": str(row["review_note"] or ""),
            "message_id": (
                str(row["message_id"]) if row["message_id"] is not None else None
            ),
            "channel_id": (
                str(row["channel_id"]) if row["channel_id"] is not None else None
            ),
            "created_at": float(row["created_at"]),
            "reviewed_at": (
                float(row["reviewed_at"]) if row["reviewed_at"] is not None else None
            ),
        }

    @staticmethod
    def _row_to_feedback(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "guild_id": str(row["guild_id"]),
            "staff_id": str(row["staff_id"]),
            "reviewer_id": str(row["reviewer_id"]),
            "rating": int(row["rating"]),
            "review": str(row["review"] or ""),
            "created_at": float(row["created_at"]),
        }

    # --- Forms ---

    def create_form(
        self,
        guild_id: int | str,
        name: str,
        questions: list[Any] | None = None,
        *,
        description: str = "",
        form_type: str = "application",
        submission_message: str = DEFAULT_SUBMISSION_MESSAGE,
        settings: dict[str, Any] | None = None,
        review_channel_id: int | str | None = None,
        accepted_role_id: int | str | None = None,
        enabled: bool = True,
        allow_empty_questions: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        cleaned_name = name.strip()[:100]
        if not cleaned_name:
            raise ValueError("Application form name cannot be empty.")
        question_items = normalize_question_items(questions if questions is not None else [])
        if not question_items and not allow_empty_questions and questions is not None:
            raise ValueError("At least one question is required.")
        ft = form_type.strip().lower() if isinstance(form_type, str) else "application"
        if ft not in VALID_FORM_TYPES:
            ft = "application"
        sub_msg = (
            str(submission_message or "").strip()[:1000]
            or DEFAULT_SUBMISSION_MESSAGE
        )
        ts = time.time() if now is None else float(now)
        rev_ch = str(review_channel_id).strip() if review_channel_id is not None else None
        if rev_ch == "":
            rev_ch = None
        acc_role = str(accepted_role_id).strip() if accepted_role_id is not None else None
        if acc_role == "":
            acc_role = None

        norm_settings = normalize_form_settings(
            settings or {},
            form_type=ft,
            accepted_role_id=acc_role,
        )
        if norm_settings["give_roles_approve"]:
            acc_role = norm_settings["give_roles_approve"][0]

        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO app_forms (
                    guild_id, name, description, questions_json,
                    review_channel_id, accepted_role_id, enabled, created_at,
                    form_type, submission_message, settings_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(guild_id),
                    cleaned_name,
                    description.strip()[:500],
                    json.dumps(question_items),
                    rev_ch,
                    acc_role,
                    1 if enabled else 0,
                    ts,
                    ft,
                    sub_msg,
                    json.dumps(norm_settings),
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM app_forms WHERE id = ?",
                (int(cur.lastrowid or 0),),
            ).fetchone()
        assert row is not None
        return self._row_to_form(row)

    def update_form(
        self,
        guild_id: int | str,
        form_id: int,
        *,
        name: str | None = None,
        description: str | None = None,
        form_type: str | None = None,
        enabled: bool | None = None,
        submission_message: str | None = None,
        questions: list[Any] | None = None,
        review_channel_id: Any = ...,
        accepted_role_id: Any = ...,
        settings: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM app_forms WHERE id = ? AND guild_id = ?",
                (int(form_id), str(guild_id)),
            ).fetchone()
            if row is None:
                return None
            current = self._row_to_form(row)

            new_name = (
                name.strip()[:100] if isinstance(name, str) and name.strip() else current["name"]
            )
            new_desc = (
                description.strip()[:500]
                if isinstance(description, str)
                else current["description"]
            )
            new_ft = (
                form_type.strip().lower()
                if isinstance(form_type, str) and form_type.strip().lower() in VALID_FORM_TYPES
                else current["form_type"]
            )
            new_enabled = bool(enabled) if enabled is not None else current["enabled"]
            new_sub_msg = (
                (submission_message.strip()[:1000] or DEFAULT_SUBMISSION_MESSAGE)
                if isinstance(submission_message, str)
                else current["submission_message"]
            )
            new_q_items = (
                normalize_question_items(questions)
                if questions is not None
                else current["question_items"]
            )

            if review_channel_id is ...:
                new_rev_ch = current["review_channel_id"]
            else:
                parsed_rc = _parse_int_id(review_channel_id)
                new_rev_ch = str(parsed_rc) if parsed_rc is not None else None

            merged_settings = dict(current["settings"])
            if isinstance(settings, dict):
                merged_settings.update(settings)

            if accepted_role_id is ...:
                acc_hint = current["accepted_role_id"]
            else:
                parsed_ar = _parse_int_id(accepted_role_id)
                acc_hint = str(parsed_ar) if parsed_ar is not None else None
                if isinstance(settings, dict) and "give_roles_approve" not in settings:
                    merged_settings["give_roles_approve"] = [acc_hint] if acc_hint else []
                elif not isinstance(settings, dict):
                    merged_settings["give_roles_approve"] = [acc_hint] if acc_hint else []

            norm_settings = normalize_form_settings(
                merged_settings,
                form_type=new_ft,
                accepted_role_id=acc_hint,
            )
            # Sync accepted_role_id with first role in give_roles_approve
            new_acc_role = (
                norm_settings["give_roles_approve"][0]
                if norm_settings["give_roles_approve"]
                else None
            )

            self._conn.execute(
                """
                UPDATE app_forms
                SET name = ?, description = ?, form_type = ?, enabled = ?,
                    submission_message = ?, questions_json = ?,
                    review_channel_id = ?, accepted_role_id = ?, settings_json = ?
                WHERE id = ? AND guild_id = ?
                """,
                (
                    new_name,
                    new_desc,
                    new_ft,
                    1 if new_enabled else 0,
                    new_sub_msg,
                    json.dumps(new_q_items),
                    new_rev_ch,
                    new_acc_role,
                    json.dumps(norm_settings),
                    int(form_id),
                    str(guild_id),
                ),
            )
            self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM app_forms WHERE id = ?", (int(form_id),)
            ).fetchone()
        return self._row_to_form(updated) if updated is not None else None

    def count_submissions_by_form(
        self, guild_id: int | str
    ) -> dict[int, dict[str, int]]:
        """Return ``{form_id: {total, pending, interview, accepted, denied}}``."""
        counts: dict[int, dict[str, int]] = {}
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT form_id, status, COUNT(*) AS cnt
                FROM app_submissions
                WHERE guild_id = ?
                GROUP BY form_id, status
                """,
                (str(guild_id),),
            ).fetchall()
        for r in rows:
            fid = int(r["form_id"])
            st = str(r["status"] or "pending").lower()
            cnt = int(r["cnt"] or 0)
            bucket = counts.setdefault(
                fid,
                {"total": 0, "pending": 0, "interview": 0, "accepted": 0, "denied": 0},
            )
            bucket["total"] += cnt
            if st in bucket:
                bucket[st] += cnt
        return counts

    def get_form(self, form_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM app_forms WHERE id = ?", (int(form_id),)
            ).fetchone()
        return self._row_to_form(row) if row is not None else None

    def list_forms(
        self, guild_id: int | str, *, enabled_only: bool = False
    ) -> list[dict[str, Any]]:
        with self._lock:
            if enabled_only:
                rows = self._conn.execute(
                    "SELECT * FROM app_forms WHERE guild_id = ? AND enabled = 1 ORDER BY id ASC",
                    (str(guild_id),),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM app_forms WHERE guild_id = ? ORDER BY id ASC",
                    (str(guild_id),),
                ).fetchall()
        return [self._row_to_form(r) for r in rows]

    def toggle_form(
        self,
        guild_id: int | str,
        form_id: int,
        *,
        enabled: bool | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM app_forms WHERE id = ? AND guild_id = ?",
                (int(form_id), str(guild_id)),
            ).fetchone()
            if row is None:
                return None
            new_enabled = (not bool(row["enabled"])) if enabled is None else bool(enabled)
            self._conn.execute(
                "UPDATE app_forms SET enabled = ? WHERE id = ? AND guild_id = ?",
                (1 if new_enabled else 0, int(form_id), str(guild_id)),
            )
            self._conn.commit()
            updated = self._conn.execute(
                "SELECT * FROM app_forms WHERE id = ?", (int(form_id),)
            ).fetchone()
        return self._row_to_form(updated) if updated is not None else None

    def delete_form(self, guild_id: int | str, form_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM app_forms WHERE id = ? AND guild_id = ?",
                (int(form_id), str(guild_id)),
            )
            self._conn.commit()
            return cur.rowcount > 0

    # --- Submissions ---

    def create_submission(
        self,
        guild_id: int | str,
        form_id: int,
        user_id: int | str,
        username: str,
        answers: list[dict[str, str]] | dict[str, str],
        *,
        message_id: int | str | None = None,
        channel_id: int | str | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO app_submissions (
                    guild_id, form_id, user_id, username, answers_json,
                    status, reviewer_id, review_note, message_id, channel_id,
                    created_at, reviewed_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', NULL, '', ?, ?, ?, NULL)
                """,
                (
                    str(guild_id),
                    int(form_id),
                    str(user_id),
                    username.strip()[:100] or str(user_id),
                    json.dumps(answers),
                    str(message_id) if message_id is not None else None,
                    str(channel_id) if channel_id is not None else None,
                    ts,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM app_submissions WHERE id = ?",
                (int(cur.lastrowid or 0),),
            ).fetchone()
        assert row is not None
        return self._row_to_submission(row)

    def get_submission(self, submission_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM app_submissions WHERE id = ?", (int(submission_id),)
            ).fetchone()
        return self._row_to_submission(row) if row is not None else None

    def list_submissions(
        self,
        guild_id: int | str,
        *,
        form_id: int | None = None,
        status: str | None = None,
        user_id: int | str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses = ["guild_id = ?"]
        params: list[Any] = [str(guild_id)]
        if form_id is not None:
            clauses.append("form_id = ?")
            params.append(int(form_id))
        if status:
            clauses.append("status = ?")
            params.append(status.strip().lower())
        if user_id is not None:
            clauses.append("user_id = ?")
            params.append(str(user_id))
        params.append(max(1, min(int(limit), 200)))
        where_sql = " AND ".join(clauses)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM app_submissions WHERE {where_sql} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_submission(r) for r in rows]

    def set_submission_message(
        self,
        submission_id: int,
        *,
        channel_id: int | str | None,
        message_id: int | str | None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE app_submissions SET channel_id = ?, message_id = ? WHERE id = ?",
                (
                    str(channel_id) if channel_id is not None else None,
                    str(message_id) if message_id is not None else None,
                    int(submission_id),
                ),
            )
            self._conn.commit()

    def update_submission_status(
        self,
        submission_id: int,
        status: str,
        *,
        reviewer_id: int | str | None = None,
        review_note: str = "",
        now: float | None = None,
    ) -> dict[str, Any] | None:
        cleaned_status = status.strip().lower()
        if cleaned_status not in APP_STATUS_BADGES:
            raise ValueError(f"Unsupported application status: {status}")
        ts = time.time() if now is None else float(now)
        with self._lock:
            cur = self._conn.execute(
                """
                UPDATE app_submissions
                SET status = ?, reviewer_id = ?, review_note = ?, reviewed_at = ?
                WHERE id = ?
                """,
                (
                    cleaned_status,
                    str(reviewer_id) if reviewer_id is not None else None,
                    review_note.strip()[:MAX_REVIEW_NOTE_LENGTH],
                    ts,
                    int(submission_id),
                ),
            )
            self._conn.commit()
            if cur.rowcount == 0:
                return None
            row = self._conn.execute(
                "SELECT * FROM app_submissions WHERE id = ?", (int(submission_id),)
            ).fetchone()
        return self._row_to_submission(row) if row is not None else None

    # --- Staff Feedback Records ---

    def record_staff_feedback(
        self,
        guild_id: int | str,
        staff_id: int | str,
        reviewer_id: int | str,
        rating: int,
        review: str = "",
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        clamped = max(1, min(5, int(rating)))
        ts = time.time() if now is None else float(now)
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO staff_feedback_records (
                    guild_id, staff_id, reviewer_id, rating, review, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    str(guild_id),
                    str(staff_id),
                    str(reviewer_id),
                    clamped,
                    (review or "").strip()[:2000],
                    ts,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM staff_feedback_records WHERE id = ?",
                (int(cur.lastrowid or 0),),
            ).fetchone()
        assert row is not None
        return self._row_to_feedback(row)

    def get_staff_feedback_summary(
        self,
        guild_id: int | str,
        staff_id: int | str,
        *,
        since_ts: float | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if since_ts is not None:
                agg = self._conn.execute(
                    """
                    SELECT COUNT(*) AS cnt, AVG(rating) AS avg_rating
                    FROM staff_feedback_records
                    WHERE guild_id = ? AND staff_id = ? AND created_at >= ?
                    """,
                    (str(guild_id), str(staff_id), float(since_ts)),
                ).fetchone()
                rows = self._conn.execute(
                    """
                    SELECT * FROM staff_feedback_records
                    WHERE guild_id = ? AND staff_id = ? AND created_at >= ?
                    ORDER BY created_at DESC LIMIT 5
                    """,
                    (str(guild_id), str(staff_id), float(since_ts)),
                ).fetchall()
            else:
                agg = self._conn.execute(
                    """
                    SELECT COUNT(*) AS cnt, AVG(rating) AS avg_rating
                    FROM staff_feedback_records
                    WHERE guild_id = ? AND staff_id = ?
                    """,
                    (str(guild_id), str(staff_id)),
                ).fetchone()
                rows = self._conn.execute(
                    """
                    SELECT * FROM staff_feedback_records
                    WHERE guild_id = ? AND staff_id = ?
                    ORDER BY created_at DESC LIMIT 5
                    """,
                    (str(guild_id), str(staff_id)),
                ).fetchall()
        count = int(agg["cnt"]) if agg is not None else 0
        avg_rating = (
            round(float(agg["avg_rating"]), 2)
            if agg is not None and agg["avg_rating"] is not None
            else None
        )
        return {
            "count": count,
            "avg_rating": avg_rating,
            "recent": [self._row_to_feedback(r) for r in rows],
        }

    def get_guild_feedback_summary(
        self, guild_id: int | str, *, since_ts: float | None = None
    ) -> dict[str, Any]:
        with self._lock:
            if since_ts is not None:
                row = self._conn.execute(
                    """
                    SELECT COUNT(*) AS cnt, AVG(rating) AS avg_rating
                    FROM staff_feedback_records
                    WHERE guild_id = ? AND created_at >= ?
                    """,
                    (str(guild_id), float(since_ts)),
                ).fetchone()
            else:
                row = self._conn.execute(
                    """
                    SELECT COUNT(*) AS cnt, AVG(rating) AS avg_rating
                    FROM staff_feedback_records
                    WHERE guild_id = ?
                    """,
                    (str(guild_id),),
                ).fetchone()
        if row is None:
            return {"count": 0, "avg_rating": None}
        return {
            "count": int(row["cnt"] or 0),
            "avg_rating": (
                round(float(row["avg_rating"]), 2)
                if row["avg_rating"] is not None
                else None
            ),
        }

    # --- Quota Digest Runs ---

    def has_quota_digest_run(self, guild_id: int | str, week_key: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM quota_digest_runs WHERE guild_id = ? AND week_key = ?",
                (str(guild_id), week_key),
            ).fetchone()
        return row is not None

    def record_quota_digest_run(
        self,
        guild_id: int | str,
        week_key: str,
        *,
        sent_at: float | None = None,
    ) -> bool:
        ts = time.time() if sent_at is None else float(sent_at)
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO quota_digest_runs (guild_id, week_key, sent_at)
                VALUES (?, ?, ?)
                """,
                (str(guild_id), week_key, ts),
            )
            self._conn.commit()
            return cur.rowcount > 0


def get_staff_ops_store(db: BotDatabase) -> StaffOpsStore:
    """Return (or lazily attach) a ``StaffOpsStore`` bound to ``db``."""
    existing = getattr(db, "_staff_ops_store", None)
    if isinstance(existing, StaffOpsStore):
        return existing
    store = StaffOpsStore(db)
    setattr(db, "_staff_ops_store", store)
    return store


# ----------------------------------------------------------------------
# 5. Infraction Expiry & Strike Escalation
# ----------------------------------------------------------------------


def _row_to_infraction_with_expiry(row: sqlite3.Row) -> dict[str, Any]:
    keys = row.keys()
    expires_at = (
        float(row["expires_at"])
        if "expires_at" in keys and row["expires_at"] is not None
        else None
    )
    return {
        "id": int(row["id"]),
        "guild_id": int(row["guild_id"]),
        "case_number": int(row["case_number"]),
        "target_user_id": int(row["target_user_id"]),
        "issuer_user_id": int(row["issuer_user_id"]),
        "action_type": str(row["action_type"]),
        "reason": str(row["reason"]),
        "notes": str(row["notes"]) if row["notes"] is not None else None,
        "created_at": float(row["created_at"]),
        "voided": bool(row["voided"]),
        "voided_by": int(row["voided_by"]) if row["voided_by"] is not None else None,
        "void_reason": (
            str(row["void_reason"]) if row["void_reason"] is not None else None
        ),
        "voided_at": (
            float(row["voided_at"]) if row["voided_at"] is not None else None
        ),
        "expires_at": expires_at,
    }


def is_infraction_active(
    record: dict[str, Any], now: float | None = None
) -> bool:
    """Return True if an infraction is neither voided nor expired."""
    if _is_voided_record(record):
        return False
    expires_at = record.get("expires_at")
    if isinstance(expires_at, (int, float)) and not isinstance(expires_at, bool):
        ts = time.time() if now is None else float(now)
        if float(expires_at) <= ts:
            return False
    return True


def create_infraction_with_expiry(
    db: BotDatabase,
    guild_id: int,
    target_user_id: int,
    issuer_user_id: int,
    action_type: str,
    reason: str,
    *,
    notes: str | None = None,
    expires_at: float | None = None,
    expires_in_days: float | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Create a staff infraction with an optional ``expires_at`` UTC epoch timestamp."""
    ts = time.time() if now is None else float(now)
    resolved_expires = expires_at
    if resolved_expires is None and expires_in_days is not None and expires_in_days > 0:
        resolved_expires = ts + float(expires_in_days) * 86400.0

    cleaned_notes = notes.strip() if isinstance(notes, str) else None
    if cleaned_notes == "":
        cleaned_notes = None

    with db._lock:
        ensure_infraction_expiry_column(db._conn)
        case_row = db._conn.execute(
            "SELECT COALESCE(MAX(case_number), 0) + 1 AS next_case "
            "FROM staff_infractions WHERE guild_id = ?",
            (int(guild_id),),
        ).fetchone()
        case_number = int(case_row["next_case"]) if case_row is not None else 1
        cur = db._conn.execute(
            """
            INSERT INTO staff_infractions (
                guild_id, case_number, target_user_id, issuer_user_id,
                action_type, reason, notes, created_at,
                voided, voided_by, void_reason, voided_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, NULL, NULL, ?)
            """,
            (
                int(guild_id),
                case_number,
                int(target_user_id),
                int(issuer_user_id),
                action_type.strip(),
                reason.strip(),
                cleaned_notes,
                ts,
                float(resolved_expires) if resolved_expires is not None else None,
            ),
        )
        db._conn.commit()
        row = db._conn.execute(
            "SELECT * FROM staff_infractions WHERE id = ?",
            (int(cur.lastrowid or 0),),
        ).fetchone()
    assert row is not None
    return _row_to_infraction_with_expiry(row)


def _list_infractions_with_expiry(
    db: BotDatabase,
    guild_id: int,
    user_id: int,
    *,
    limit: int = 100,
) -> list[dict[str, Any]]:
    with db._lock:
        ensure_infraction_expiry_column(db._conn)
        rows = db._conn.execute(
            """
            SELECT * FROM staff_infractions
            WHERE guild_id = ? AND target_user_id = ?
            ORDER BY case_number DESC
            LIMIT ?
            """,
            (int(guild_id), int(user_id), max(1, int(limit))),
        ).fetchall()
    return [_row_to_infraction_with_expiry(r) for r in rows]


def list_active_infractions(
    db: BotDatabase,
    guild_id: int,
    user_id: int,
    *,
    now: float | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """Return non-voided, non-expired infractions for ``user_id`` in ``guild_id``."""
    ts = time.time() if now is None else float(now)
    with db._lock:
        ensure_infraction_expiry_column(db._conn)
        rows = db._conn.execute(
            """
            SELECT * FROM staff_infractions
            WHERE guild_id = ?
              AND target_user_id = ?
              AND voided = 0
              AND (expires_at IS NULL OR expires_at > ?)
            ORDER BY case_number DESC
            LIMIT ?
            """,
            (int(guild_id), int(user_id), ts, max(1, int(limit))),
        ).fetchall()
    return [_row_to_infraction_with_expiry(r) for r in rows]


def count_active_infractions(
    db: BotDatabase,
    guild_id: int,
    user_id: int,
    *,
    now: float | None = None,
) -> int:
    """Count active (non-voided, non-expired) infractions for ``user_id`` in ``guild_id``."""
    ts = time.time() if now is None else float(now)
    with db._lock:
        ensure_infraction_expiry_column(db._conn)
        row = db._conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM staff_infractions
            WHERE guild_id = ?
              AND target_user_id = ?
              AND voided = 0
              AND (expires_at IS NULL OR expires_at > ?)
            """,
            (int(guild_id), int(user_id), ts),
        ).fetchone()
    return int(row["cnt"]) if row is not None else 0


async def maybe_post_strike_escalation(
    bot: Any,
    guild: discord.Guild,
    cfg: GuildConfig | Any | None,
    target: discord.abc.User | Any,
    active_count: int,
    latest_record: dict[str, Any] | None = None,
) -> discord.Message | None:
    """Post a red management-review alert embed when active infractions reach threshold."""
    if cfg is None:
        return None
    raw_threshold = getattr(cfg, "infraction_escalation_threshold", 0)
    try:
        threshold = int(raw_threshold or 0)
    except (TypeError, ValueError):
        threshold = 0
    if threshold <= 0 or active_count < threshold:
        return None

    channel: Any = None
    for attr in (
        "infraction_escalation_channel_id",
        "infraction_channel_id",
        "staff_infractions_channel_id",
        "mod_log_channel_id",
        "log_channel_id",
    ):
        cid = _parse_int_id(getattr(cfg, attr, None))
        if cid is not None:
            channel = resolve_text_channel(guild, cid, bot=bot)
            if channel is not None:
                break
    if channel is None:
        return None

    target_mention = getattr(target, "mention", None) or f"<@{getattr(target, 'id', 0)}>"
    target_id = getattr(target, "id", "unknown")
    guild_name = getattr(guild, "name", None) or "Staff Management"

    embed = discord.Embed(
        title="🚨 Infraction Escalation Alert — Management Review Required",
        description=(
            f"{target_mention} (`{target_id}`) has reached **{active_count}** active "
            f"infraction{'s' if active_count != 1 else ''} (threshold: **{threshold}**).\n"
            "Senior management review is recommended."
        ),
        colour=ESCALATION_ALERT_COLOUR,
        timestamp=datetime.now(timezone.utc),
    )
    avatar_url = _resolve_avatar_url(target)
    if avatar_url:
        embed.set_thumbnail(url=avatar_url)

    embed.add_field(
        name="Staff Member",
        value=f"{target_mention} (`{target_id}`)",
        inline=True,
    )
    embed.add_field(
        name="Active Infractions",
        value=f"**{active_count}** / {threshold}",
        inline=True,
    )
    if latest_record:
        case_num = latest_record.get("case_number") or latest_record.get("id") or "?"
        action_type = str(latest_record.get("action_type") or "Infraction")
        reason = _truncate(str(latest_record.get("reason") or "No reason provided."), 400)
        exp = latest_record.get("expires_at")
        exp_line = (
            f"\nExpires: <t:{int(exp)}:R>"
            if isinstance(exp, (int, float)) and not isinstance(exp, bool) and exp > 0
            else ""
        )
        embed.add_field(
            name="Latest Infraction",
            value=f"**Case #{case_num}** • **{action_type}** — {reason}{exp_line}",
            inline=False,
        )
    embed.set_footer(
        text=f"{guild_name} • Strike Escalation",
        icon_url=_resolve_guild_icon_url(guild),
    )

    try:
        sent: discord.Message = await channel.send(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return sent
    except discord.HTTPException as exc:
        logger.warning(
            "Failed to post strike escalation alert in guild %s: %s",
            getattr(guild, "id", "unknown"),
            exc,
        )
        return None


# ----------------------------------------------------------------------
# 2. Staff Applications (Review Embeds, Persistent Dynamic Buttons, Modals)
# ----------------------------------------------------------------------


def _normalize_answers(
    raw_answers: Any, questions: list[str]
) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    if isinstance(raw_answers, list):
        for idx, item in enumerate(raw_answers):
            if isinstance(item, dict):
                q = str(item.get("question") or (questions[idx] if idx < len(questions) else f"Question {idx + 1}"))
                a = str(item.get("answer") or "")
                pairs.append((q, a))
            else:
                q = questions[idx] if idx < len(questions) else f"Question {idx + 1}"
                pairs.append((q, str(item)))
    elif isinstance(raw_answers, dict):
        for q, a in raw_answers.items():
            pairs.append((str(q), str(a)))
    return pairs


def build_application_review_embed(
    form: dict[str, Any],
    submission: dict[str, Any],
    *,
    guild: discord.Guild | None = None,
    applicant: discord.abc.User | None = None,
    config: GuildConfig | None = None,
) -> discord.Embed:
    """Build the review card embed for a submitted staff application."""
    del config  # Status colour intentionally reflects application review stage.
    status = str(submission.get("status") or "pending").lower()
    colour = APP_STATUS_COLOURS.get(status, APP_PENDING_COLOUR)
    badge = APP_STATUS_BADGES.get(status, status.title())
    form_name = str(form.get("name") or "Staff Application")
    sub_id = submission.get("id", "?")
    created_at = float(submission.get("created_at") or time.time())

    embed = discord.Embed(
        title=f"Staff Application — {form_name}",
        colour=colour,
        timestamp=datetime.fromtimestamp(created_at, tz=timezone.utc),
    )

    avatar_url = _resolve_avatar_url(applicant) if applicant is not None else None
    if avatar_url:
        embed.set_thumbnail(url=avatar_url)

    user_id = str(submission.get("user_id") or "")
    username = str(submission.get("username") or user_id)
    embed.add_field(
        name="Applicant",
        value=f"<@{user_id}> (`{username}`)" if user_id.isdigit() else username,
        inline=True,
    )
    embed.add_field(name="Department", value=form_name[:256], inline=True)
    embed.add_field(name="Status", value=badge, inline=True)

    questions = list(form.get("questions") or [])
    qa_pairs = _normalize_answers(submission.get("answers"), questions)
    max_qa_fields = 18
    for idx, (question, answer) in enumerate(qa_pairs[:max_qa_fields], start=1):
        field_name = _truncate(f"Q{idx}. {question}", 256)
        field_val = _truncate(answer or "No response provided.", 1024)
        embed.add_field(name=field_name, value=field_val, inline=False)

    if len(qa_pairs) > max_qa_fields:
        overflow_lines = [
            f"**Q{idx}. {_truncate(q, 100)}**\n{_truncate(a or 'N/A', 220)}"
            for idx, (q, a) in enumerate(qa_pairs[max_qa_fields:], start=max_qa_fields + 1)
        ]
        embed.add_field(
            name="Additional Responses",
            value=_format_joined_lines(overflow_lines, limit=1024),
            inline=False,
        )

    if submission.get("reviewer_id"):
        reviewer_id = str(submission["reviewer_id"])
        reviewed_at = submission.get("reviewed_at")
        when_str = (
            f" (<t:{int(reviewed_at)}:R>)"
            if isinstance(reviewed_at, (int, float)) and reviewed_at > 0
            else ""
        )
        embed.add_field(
            name="Reviewed By",
            value=f"<@{reviewer_id}>{when_str}",
            inline=True,
        )
    review_note = str(submission.get("review_note") or "").strip()
    if review_note:
        embed.add_field(
            name="Review Note",
            value=_truncate(review_note, 1024),
            inline=False,
        )

    guild_name = getattr(guild, "name", None) or "Vector Applications"
    embed.set_footer(
        text=f"{guild_name} • Application #{sub_id}",
        icon_url=_resolve_guild_icon_url(guild),
    )
    return embed


def _format_dm_template(
    template: str,
    *,
    applicant_mention: str,
    username: str,
    form_name: str,
    guild_name: str,
    note: str,
    sub_id: int,
) -> str:
    rendered = template
    replacements = {
        "{user}": applicant_mention,
        "{username}": username,
        "{form}": form_name,
        "{server}": guild_name,
        "{note}": note or "None",
        "{id}": str(sub_id),
    }
    for token, value in replacements.items():
        rendered = rendered.replace(token, value)
    return rendered[:4000]


async def _send_responder_copy_dm(
    bot: Any,
    guild: discord.Guild,
    form: dict[str, Any],
    submission: dict[str, Any],
    *,
    applicant: Any = None,
) -> bool:
    """Best-effort DM sending a responder a copy of their submitted answers."""
    settings = _as_dict(form.get("settings"))
    if not bool(settings.get("send_copy_dm", False)):
        return False

    dm_target = applicant
    applicant_id = _parse_int_id(submission.get("user_id"))
    if dm_target is None and applicant_id is not None:
        if hasattr(bot, "get_user"):
            dm_target = bot.get_user(applicant_id)
        if dm_target is None and hasattr(bot, "fetch_user"):
            try:
                dm_target = await bot.fetch_user(applicant_id)
            except discord.HTTPException:
                dm_target = None
    if dm_target is None or not hasattr(dm_target, "send"):
        return False

    embed = discord.Embed(
        title=f"Response Copy — {form.get('name', 'Application')}",
        description=str(form.get("submission_message") or DEFAULT_SUBMISSION_MESSAGE)[:2000],
        colour=APP_PENDING_COLOUR,
        timestamp=datetime.now(timezone.utc),
    )
    qa_pairs = _normalize_answers(submission.get("answers"), list(form.get("questions") or []))
    for idx, (question, answer) in enumerate(qa_pairs[:18], start=1):
        embed.add_field(
            name=_truncate(f"Q{idx}. {question}", 256),
            value=_truncate(answer or "No response provided.", 1024),
            inline=False,
        )
    embed.set_footer(
        text=f"{getattr(guild, 'name', 'Vector')} • Submission #{submission.get('id', '?')}",
        icon_url=_resolve_guild_icon_url(guild),
    )
    try:
        await dm_target.send(embed=embed)
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False


async def apply_submission_decision(
    bot: Any,
    guild: discord.Guild,
    submission_id: int,
    action: str,
    *,
    reviewer_id: int | str,
    reviewer_display: str = "",
    note: str = "",
    source_message: discord.Message | None = None,
) -> dict[str, Any]:
    """Finalize or stage an application submission across Discord and Web Studio.

    Updates SQLite, applies configured multi-role add/remove rules, edits the
    Discord review card, posts to ``results_channel_id`` if configured, and
    DMs the applicant using custom Approved/Denied templates when set.
    """
    store = get_staff_ops_store(bot.db)
    sub = await bot.db.run(store.get_submission, int(submission_id))
    if sub is None or str(sub["guild_id"]) != str(guild.id):
        return {"ok": False, "status_code": 404, "error": f"Application #{submission_id} could not be found."}

    if str(sub["status"]).lower() in {"accepted", "denied"}:
        return {
            "ok": False,
            "status_code": 409,
            "error": f"Application #{submission_id} has already been finalized as {sub['status']}.",
        }

    norm_action = action.strip().lower()
    status_map = {
        "accept": "accepted",
        "approve": "accepted",
        "accepted": "accepted",
        "interview": "interview",
        "stage": "interview",
        "deny": "denied",
        "denied": "denied",
    }
    if norm_action not in status_map:
        return {"ok": False, "status_code": 400, "error": f"Unsupported action: {action}"}
    new_status = status_map[norm_action]
    cleaned_note = note.strip()[:MAX_REVIEW_NOTE_LENGTH]

    updated = await bot.db.run(
        store.update_submission_status,
        int(submission_id),
        new_status,
        reviewer_id=reviewer_id,
        review_note=cleaned_note,
    )
    if updated is None:
        return {"ok": False, "status_code": 500, "error": f"Could not update application #{submission_id}."}

    from erlc_bot.audit_log import record_audit_event

    await record_audit_event(
        bot,
        guild.id,
        category="applications",
        action=f"application.{new_status}",
        actor_id=reviewer_id,
        actor_name=reviewer_display or str(reviewer_id),
        source=("discord" if source_message is not None else "web"),
        target=str(updated.get("username") or updated.get("user_id") or submission_id),
        summary=f"Marked Application #{submission_id} as {new_status}",
        details={"note": cleaned_note or None},
    )

    form = await bot.db.run(store.get_form, int(updated["form_id"])) or {
        "id": updated["form_id"],
        "name": "Staff Application",
        "questions": [],
        "question_items": [],
        "accepted_role_id": None,
        "settings": normalize_form_settings({}),
    }
    raw_settings = form.get("settings")
    settings: dict[str, Any] = (
        raw_settings
        if isinstance(raw_settings, dict)
        else normalize_form_settings({}, accepted_role_id=form.get("accepted_role_id"))
    )
    config = bot.config_store.get(guild.id) if hasattr(bot, "config_store") else None

    applicant_id = _parse_int_id(updated.get("user_id"))
    applicant_member: Any = None
    if applicant_id is not None:
        if hasattr(guild, "get_member"):
            applicant_member = guild.get_member(applicant_id)
        if applicant_member is None and hasattr(guild, "fetch_member"):
            try:
                applicant_member = await guild.fetch_member(applicant_id)
            except (discord.NotFound, discord.HTTPException):
                applicant_member = None

    # Role automation (add/remove roles on approval or denial, best-effort)
    add_role_ids: list[str] = []
    remove_role_ids: list[str] = []
    if new_status == "accepted":
        add_role_ids = list(settings.get("give_roles_approve") or [])
        if not add_role_ids and form.get("accepted_role_id"):
            add_role_ids = [str(form["accepted_role_id"])]
        remove_role_ids = list(settings.get("remove_roles_approve") or [])
    elif new_status == "denied":
        add_role_ids = list(settings.get("give_roles_deny") or [])
        remove_role_ids = list(settings.get("remove_roles_deny") or [])

    added_roles: list[int] = []
    removed_roles: list[int] = []
    role_errors = 0
    reason_actor = reviewer_display or str(reviewer_id)
    role_reason = f"Application #{submission_id} {new_status} by {reason_actor}"

    if applicant_member is not None and hasattr(guild, "get_role"):
        if hasattr(applicant_member, "add_roles"):
            for raw_rid in add_role_ids:
                rid = _parse_int_id(raw_rid)
                role = guild.get_role(rid) if rid is not None else None
                if role is None:
                    continue
                try:
                    await applicant_member.add_roles(role, reason=role_reason)
                    added_roles.append(int(role.id))
                except (discord.Forbidden, discord.HTTPException) as exc:
                    role_errors += 1
                    logger.warning(
                        "Could not assign role %s for application #%s in guild %s: %s",
                        role.id,
                        submission_id,
                        guild.id,
                        exc,
                    )
        if hasattr(applicant_member, "remove_roles"):
            for raw_rid in remove_role_ids:
                rid = _parse_int_id(raw_rid)
                role = guild.get_role(rid) if rid is not None else None
                if role is None:
                    continue
                try:
                    await applicant_member.remove_roles(role, reason=role_reason)
                    removed_roles.append(int(role.id))
                except (discord.Forbidden, discord.HTTPException) as exc:
                    role_errors += 1
                    logger.warning(
                        "Could not remove role %s for application #%s in guild %s: %s",
                        role.id,
                        submission_id,
                        guild.id,
                        exc,
                    )

    role_notes: list[str] = []
    if added_roles:
        mentions = ", ".join(f"<@&{rid}>" for rid in added_roles)
        role_notes.append(f"Assigned role{'s' if len(added_roles) != 1 else ''} {mentions}.")
    if removed_roles:
        mentions = ", ".join(f"<@&{rid}>" for rid in removed_roles)
        role_notes.append(f"Removed role{'s' if len(removed_roles) != 1 else ''} {mentions}.")
    if role_errors:
        role_notes.append("Some role changes failed (check bot role hierarchy).")
    role_note = (" " + " ".join(role_notes)) if role_notes else ""

    # Edit Discord review card message (embed colour, status badge, and buttons)
    embed = build_application_review_embed(
        form,
        updated,
        guild=guild,
        applicant=applicant_member,
        config=config,
    )
    view = build_application_review_view(int(submission_id), status=new_status)

    edited_card = False
    if source_message is not None and hasattr(source_message, "edit"):
        try:
            await source_message.edit(embed=embed, view=view)
            edited_card = True
        except discord.HTTPException:
            pass
    if not edited_card:
        ch_id = _parse_int_id(updated.get("channel_id"))
        msg_id = _parse_int_id(updated.get("message_id"))
        ch = resolve_text_channel(guild, ch_id, bot=bot) if ch_id is not None else None
        if ch is not None and msg_id is not None:
            try:
                if hasattr(ch, "get_partial_message"):
                    await ch.get_partial_message(msg_id).edit(embed=embed, view=view)
                elif hasattr(ch, "fetch_message"):
                    fetched = await ch.fetch_message(msg_id)
                    await fetched.edit(embed=embed, view=view)
            except discord.HTTPException:
                pass

    # Post to Results Channel on final decision (best-effort)
    results_posted = False
    results_cid = _parse_int_id(settings.get("results_channel_id"))
    if new_status in {"accepted", "denied"} and results_cid is not None:
        res_ch = resolve_text_channel(guild, results_cid, bot=bot)
        if res_ch is not None and hasattr(res_ch, "send"):
            applicant_ref = (
                f"<@{updated['user_id']}>"
                if str(updated.get("user_id") or "").isdigit()
                else str(updated.get("username") or "Applicant")
            )
            res_embed = discord.Embed(
                title=f"Application Result — {form.get('name', 'Application')}",
                description=(
                    f"**Applicant:** {applicant_ref} (`{updated.get('username', '')}`)\n"
                    f"**Outcome:** {APP_STATUS_BADGES.get(new_status, new_status.title())}\n"
                    f"**Reviewed By:** <@{reviewer_id}>"
                ),
                colour=APP_STATUS_COLOURS.get(new_status, APP_PENDING_COLOUR),
                timestamp=datetime.now(timezone.utc),
            )
            if cleaned_note:
                res_embed.add_field(name="Note", value=cleaned_note[:1024], inline=False)
            res_embed.set_footer(
                text=f"{getattr(guild, 'name', 'Vector')} • Application #{submission_id}",
                icon_url=_resolve_guild_icon_url(guild),
            )
            try:
                await res_ch.send(
                    embed=res_embed,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                results_posted = True
            except discord.HTTPException as exc:
                logger.warning(
                    "Could not post application result #%s in guild %s: %s",
                    submission_id,
                    guild.id,
                    exc,
                )

    # Best-effort DM to applicant (honoring custom approved_dm / denied_dm templates)
    dm_target: Any = applicant_member
    if dm_target is None and applicant_id is not None:
        if hasattr(bot, "get_user"):
            dm_target = bot.get_user(applicant_id)
        if dm_target is None and hasattr(bot, "fetch_user"):
            try:
                dm_target = await bot.fetch_user(applicant_id)
            except discord.HTTPException:
                dm_target = None

    dm_sent = False
    if dm_target is not None and hasattr(dm_target, "send"):
        custom_template = ""
        if new_status == "accepted":
            custom_template = str(settings.get("approved_dm") or "").strip()
        elif new_status == "denied":
            custom_template = str(settings.get("denied_dm") or "").strip()

        if custom_template:
            dm_desc = _format_dm_template(
                custom_template,
                applicant_mention=f"<@{updated['user_id']}>",
                username=str(updated.get("username") or ""),
                form_name=str(form.get("name") or "Application"),
                guild_name=str(getattr(guild, "name", "this server")),
                note=cleaned_note,
                sub_id=int(submission_id),
            )
        else:
            dm_desc = (
                f"Your staff application **#{submission_id}** for **{guild.name}** "
                f"has been updated to **{APP_STATUS_BADGES.get(new_status, new_status.title())}**."
            )

        dm_embed = discord.Embed(
            title=f"Application Update — {form.get('name', 'Staff Application')}",
            description=dm_desc,
            colour=APP_STATUS_COLOURS.get(new_status, APP_PENDING_COLOUR),
            timestamp=datetime.now(timezone.utc),
        )
        if cleaned_note and "{note}" not in custom_template:
            dm_embed.add_field(name="Reviewer Note", value=cleaned_note[:1024], inline=False)
        dm_embed.set_footer(
            text=f"{guild.name} • Application #{submission_id}",
            icon_url=_resolve_guild_icon_url(guild),
        )
        try:
            await dm_target.send(embed=dm_embed)
            dm_sent = True
        except (discord.Forbidden, discord.HTTPException):
            dm_sent = False

    return {
        "ok": True,
        "status_code": 200,
        "submission": updated,
        "new_status": new_status,
        "role_note": role_note,
        "added_roles": added_roles,
        "removed_roles": removed_roles,
        "dm_sent": dm_sent,
        "results_posted": results_posted,
    }


class ApplicationDecisionModal(ui.Modal):
    """Modal prompting a staff reviewer for an optional note/reason before updating an application."""

    def __init__(
        self,
        *,
        action: str,
        submission_id: int,
        source_message: discord.Message | None = None,
    ) -> None:
        title_map = {
            "accept": f"Accept Application #{submission_id}",
            "interview": f"Interview Application #{submission_id}",
            "deny": f"Deny Application #{submission_id}",
        }
        super().__init__(title=title_map.get(action, f"Review Application #{submission_id}")[:45])
        self.action = action
        self.submission_id = submission_id
        self.source_message = source_message
        self.note_input: ui.TextInput[ApplicationDecisionModal] = ui.TextInput(
            label="Review Note / Reason (Optional)",
            style=discord.TextStyle.paragraph,
            placeholder="Optional feedback or next steps to include on the card and DM...",
            required=False,
            max_length=MAX_REVIEW_NOTE_LENGTH,
        )
        self.add_item(self.note_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "This action can only be completed inside a server.",
                ephemeral=True,
            )
            return

        bot: Any = interaction.client
        guild = interaction.guild
        config = bot.config_store.get(guild.id)
        if not _can_review_applications(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} You do not have permission to review staff applications.",
                ephemeral=True,
            )
            return

        result = await apply_submission_decision(
            bot,
            guild,
            self.submission_id,
            self.action,
            reviewer_id=interaction.user.id,
            reviewer_display=str(interaction.user),
            note=str(self.note_input.value or "").strip(),
            source_message=self.source_message or getattr(interaction, "message", None),
        )
        if not result.get("ok"):
            await interaction.response.send_message(
                f"{em('failure', '❌')} {result.get('error', 'Could not update application.')}",
                ephemeral=True,
            )
            return

        new_status = str(result["new_status"])
        role_note = str(result.get("role_note") or "")
        dm_status = (
            "Applicant notified via DM."
            if result.get("dm_sent")
            else "Applicant DMs were closed."
        )
        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Application **#{self.submission_id}** marked as "
            f"**{APP_STATUS_BADGES.get(new_status, new_status.title())}**.{role_note} {dm_status}",
            ephemeral=True,
        )


class ApplicationReviewActionButton(
    ui.DynamicItem[ui.Button],
    template=r"vector:app:(?P<action>accept|interview|deny):(?P<sub_id>[0-9]+)",
):
    """Persistent button for Accept / Interview / Deny on staff application review cards."""

    def __init__(
        self,
        action: str,
        sub_id: int,
        *,
        disabled: bool = False,
    ) -> None:
        meta: dict[str, tuple[str, discord.ButtonStyle, str]] = {
            "accept": ("Accept", discord.ButtonStyle.success, "✅"),
            "interview": ("Interview", discord.ButtonStyle.primary, "💬"),
            "deny": ("Deny", discord.ButtonStyle.danger, "❌"),
        }
        label, style, emoji = meta[action]
        super().__init__(
            ui.Button(
                label=label,
                style=style,
                emoji=emoji,
                custom_id=f"vector:app:{action}:{sub_id}",
                disabled=disabled,
            )
        )
        self.action = action
        self.sub_id = int(sub_id)

    @classmethod
    async def from_custom_id(  # type: ignore[override]
        cls,
        interaction: discord.Interaction,
        item: ui.Button[Any],
        match: re.Match[str],
    ) -> ApplicationReviewActionButton:
        return cls(
            action=match["action"],
            sub_id=int(match["sub_id"]),
            disabled=bool(getattr(item, "disabled", False)),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "This application card can only be reviewed inside a server.",
                ephemeral=True,
            )
            return

        bot: Any = interaction.client
        config = bot.config_store.get(interaction.guild.id)
        if not _can_review_applications(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only authorized staff or Mod Managers can review applications.",
                ephemeral=True,
            )
            return

        store = get_staff_ops_store(bot.db)
        sub = await bot.db.run(store.get_submission, self.sub_id)
        if sub is None or str(sub["guild_id"]) != str(interaction.guild.id):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Application #{self.sub_id} was not found.",
                ephemeral=True,
            )
            return

        if str(sub["status"]).lower() in {"accepted", "denied"}:
            await interaction.response.send_message(
                f"Application **#{self.sub_id}** is already finalized (**{sub['status']}**).",
                ephemeral=True,
            )
            return

        modal = ApplicationDecisionModal(
            action=self.action,
            submission_id=self.sub_id,
            source_message=interaction.message,
        )
        await interaction.response.send_modal(modal)


class ApplicationReviewView(ui.View):
    """Persistent review action bar attached to application review embeds."""

    def __init__(self, submission_id: int, *, status: str = "pending") -> None:
        super().__init__(timeout=None)
        norm = status.strip().lower()
        finalized = norm in {"accepted", "denied"}
        in_interview = norm == "interview"
        self.add_item(
            ApplicationReviewActionButton("accept", submission_id, disabled=finalized)
        )
        self.add_item(
            ApplicationReviewActionButton(
                "interview", submission_id, disabled=finalized or in_interview
            )
        )
        self.add_item(
            ApplicationReviewActionButton("deny", submission_id, disabled=finalized)
        )


def build_application_review_view(
    submission_id: int, *, status: str = "pending"
) -> ApplicationReviewView:
    """Construct the persistent review button view for ``submission_id``."""
    return ApplicationReviewView(submission_id, status=status)


STAFF_OPS_DYNAMIC_ITEMS = (ApplicationReviewActionButton,)


async def post_application_review_card(
    bot: Any,
    guild: discord.Guild,
    form: dict[str, Any],
    submission: dict[str, Any],
    *,
    applicant: discord.abc.User | None = None,
) -> discord.Message | None:
    """Post the review embed + persistent buttons into ``form['review_channel_id']``."""
    ch_id = _parse_int_id(form.get("review_channel_id"))
    if ch_id is None:
        return None
    channel = resolve_text_channel(guild, ch_id, bot=bot)
    if channel is None:
        return None

    config = bot.config_store.get(guild.id) if hasattr(bot, "config_store") else None
    embed = build_application_review_embed(
        form,
        submission,
        guild=guild,
        applicant=applicant,
        config=config,
    )
    view = build_application_review_view(
        int(submission["id"]), status=str(submission.get("status") or "pending")
    )
    try:
        sent: discord.Message = await channel.send(
            embed=embed,
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException as exc:
        logger.warning(
            "Could not post application #%s review card in guild %s: %s",
            submission.get("id"),
            guild.id,
            exc,
        )
        return None

    store = get_staff_ops_store(bot.db)
    await bot.db.run(
        store.set_submission_message,
        int(submission["id"]),
        channel_id=getattr(channel, "id", ch_id),
        message_id=getattr(sent, "id", None),
    )
    return sent


class ApplicationSubmitModal(ui.Modal):
    """Discord modal for forms with <= 5 questions."""

    def __init__(self, form: dict[str, Any]) -> None:
        super().__init__(title=_truncate(f"Apply: {form['name']}", 45))
        self.form = form
        self.questions: list[str] = list(form.get("questions") or [])[:MAX_MODAL_QUESTIONS]
        self.inputs: list[ui.TextInput[ApplicationSubmitModal]] = []
        for idx, question in enumerate(self.questions, start=1):
            label = _truncate(question, 45)
            inp: ui.TextInput[ApplicationSubmitModal] = ui.TextInput(
                label=label,
                style=discord.TextStyle.paragraph,
                placeholder=_truncate(question, 100),
                required=True,
                max_length=MAX_ANSWER_LENGTH,
                custom_id=f"app_q_{idx}",
            )
            self.inputs.append(inp)
            self.add_item(inp)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "Applications can only be submitted inside a server.",
                ephemeral=True,
            )
            return

        bot: Any = interaction.client
        store = get_staff_ops_store(bot.db)
        answers = [
            {"question": q, "answer": str(inp.value or "").strip()}
            for q, inp in zip(self.questions, self.inputs, strict=False)
        ]
        username = (
            getattr(interaction.user, "display_name", None)
            or getattr(interaction.user, "name", None)
            or str(interaction.user.id)
        )
        sub = await bot.db.run(
            store.create_submission,
            interaction.guild.id,
            int(self.form["id"]),
            interaction.user.id,
            username,
            answers,
        )
        await post_application_review_card(
            bot,
            interaction.guild,
            self.form,
            sub,
            applicant=interaction.user,
        )
        await _send_responder_copy_dm(
            bot,
            interaction.guild,
            self.form,
            sub,
            applicant=interaction.user,
        )
        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Your **{self.form['name']}** application "
            f"(**#{sub['id']}**) has been submitted for staff review!",
            ephemeral=True,
        )


# ----------------------------------------------------------------------
# Discord Commands: /apply and /applications
# ----------------------------------------------------------------------


def _application_portal_url(guild_id: int, form_id: int | None = None) -> str:
    base = get_dashboard_base_url().rstrip("/")
    if form_id is not None:
        return f"{base}/apply/{guild_id}/{form_id}"
    return f"{base}/apply/{guild_id}"


def build_apply_command(bot: ErlcBot) -> app_commands.Command[Any, ..., Any]:
    """Build the `/apply [department]` slash command with enabled-form autocomplete."""

    @app_commands.command(
        name="apply",
        description="Apply for an open staff department via Discord modal or web form",
    )
    @app_commands.guild_only()
    @app_commands.describe(department="Department application form to open")
    async def apply_cmd(
        interaction: discord.Interaction,
        department: str | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "This command can only be used inside a server.",
                ephemeral=True,
            )
            return

        store = get_staff_ops_store(bot.db)
        forms = await bot.db.run(store.list_forms, interaction.guild.id, enabled_only=True)
        if not forms:
            await interaction.response.send_message(
                "There are currently no open staff applications in this server.",
                ephemeral=True,
            )
            return

        selected: dict[str, Any] | None = None
        if department:
            cleaned = department.strip().lower()
            for f in forms:
                if str(f["id"]) == cleaned or str(f["name"]).strip().lower() == cleaned:
                    selected = f
                    break
            if selected is None:
                for f in forms:
                    if cleaned in str(f["name"]).strip().lower():
                        selected = f
                        break
            if selected is None:
                await interaction.response.send_message(
                    f"{em('failure', '❌')} Could not find an open application matching `{department}`.",
                    ephemeral=True,
                )
                return
        elif len(forms) == 1:
            selected = forms[0]

        if selected is None:
            portal_url = _application_portal_url(interaction.guild.id)
            lines = [
                f"• **{f['name']}** ({len(f['questions'])} question{'s' if len(f['questions']) != 1 else ''}) — "
                f"[Apply on Web]({_application_portal_url(interaction.guild.id, int(f['id']))})"
                + (f"\n  _{_truncate(f['description'], 120)}_" if f.get("description") else "")
                for f in forms
            ]
            embed = discord.Embed(
                title=f"📋 Open Staff Applications — {interaction.guild.name}",
                description=(
                    f"Run `/apply department:<name>` or apply directly on the web portal:\n"
                    f"**[Open Application Portal]({portal_url})**\n\n"
                    + "\n".join(lines)
                )[:4096],
                colour=guild_embed_colour(bot, interaction.guild.id, APP_PENDING_COLOUR),
            )
            view = ui.View()
            view.add_item(
                ui.Button(
                    label="Open Web Applications",
                    style=discord.ButtonStyle.link,
                    url=portal_url,
                )
            )
            await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
            return

        questions = list(selected.get("questions") or [])
        q_items = list(selected.get("question_items") or [])
        has_rich_types = any(
            str(q.get("type") or "short_text")
            not in {"short_text", "paragraph", "number"}
            for q in q_items
            if isinstance(q, dict)
        )
        web_url = _application_portal_url(interaction.guild.id, int(selected["id"]))
        if 1 <= len(questions) <= MAX_MODAL_QUESTIONS and not has_rich_types:
            await interaction.response.send_modal(ApplicationSubmitModal(selected))
            return

        reason_line = (
            f"This application has **{len(questions)} questions**, so please complete it using our web form:"
            if len(questions) > MAX_MODAL_QUESTIONS
            else "Complete this form using our interactive web form:"
        )
        embed = discord.Embed(
            title=f"📋 Apply — {selected['name']}",
            description=(
                (f"{selected['description']}\n\n" if selected.get("description") else "")
                + f"{reason_line}\n"
                f"👉 **[Open {selected['name']} Application]({web_url})**"
            )[:4096],
            colour=guild_embed_colour(bot, interaction.guild.id, APP_PENDING_COLOUR),
        )
        view = ui.View()
        view.add_item(
            ui.Button(
                label=f"Apply for {selected['name']}"[:80],
                style=discord.ButtonStyle.link,
                url=web_url,
            )
        )
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)

    @apply_cmd.autocomplete("department")
    async def apply_department_autocomplete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        if interaction.guild is None:
            return []
        store = get_staff_ops_store(bot.db)
        forms = await bot.db.run(store.list_forms, interaction.guild.id, enabled_only=True)
        needle = current.strip().lower()
        choices: list[app_commands.Choice[str]] = []
        for f in forms:
            name = str(f["name"])
            if not needle or needle in name.lower():
                choices.append(app_commands.Choice(name=name[:100], value=str(f["id"])))
            if len(choices) >= 25:
                break
        return choices

    return apply_cmd


def build_applications_group(bot: ErlcBot) -> app_commands.Group:
    """Build the `/applications` admin/mod-manager management command group."""
    group = app_commands.Group(
        name="applications",
        description="Create and manage department staff application forms",
        guild_only=True,
    )

    @group.command(
        name="create",
        description="Create a new staff application form (pipe-separated questions)",
    )
    @app_commands.describe(
        name="Department or role name (e.g. Moderator)",
        review_channel="Channel where submitted applications will be posted for review",
        questions="Pipe-separated list of questions (e.g. 'Why do you want to join? | Age? | Timezone?')",
        accepted_role="Optional role automatically granted when an application is accepted",
        description="Optional short description shown on the application page",
    )
    async def apps_create_cmd(
        interaction: discord.Interaction,
        name: str,
        review_channel: discord.TextChannel,
        questions: str,
        accepted_role: discord.Role | None = None,
        description: str = "",
    ) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not is_staff_mod_manager(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only Mod Managers or server administrators can manage application forms.",
                ephemeral=True,
            )
            return

        parsed_questions = [q.strip() for q in questions.split("|") if q.strip()]
        if not parsed_questions:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Provide at least one question separated by `|`.",
                ephemeral=True,
            )
            return
        if len(parsed_questions) > MAX_QUESTIONS_PER_FORM:
            await interaction.response.send_message(
                f"{em('failure', '❌')} A form can have at most {MAX_QUESTIONS_PER_FORM} questions.",
                ephemeral=True,
            )
            return

        store = get_staff_ops_store(bot.db)
        form = await bot.db.run(
            store.create_form,
            interaction.guild.id,
            name,
            parsed_questions,
            description=description,
            review_channel_id=review_channel.id,
            accepted_role_id=accepted_role.id if accepted_role is not None else None,
        )
        web_url = _application_portal_url(interaction.guild.id, int(form["id"]))
        mode_note = (
            "Discord Modal + Web Form"
            if len(form["questions"]) <= MAX_MODAL_QUESTIONS
            else "Web Form (>5 questions)"
        )
        embed = discord.Embed(
            title=f"{em('checkmark', '✅')} Application Form Created — {form['name']}",
            description=(
                f"**Form ID:** `{form['id']}`\n"
                f"**Mode:** {mode_note}\n"
                f"**Review Channel:** <#{review_channel.id}>\n"
                f"**Accepted Role:** {accepted_role.mention if accepted_role else 'None'}\n"
                f"**Web Link:** {web_url}"
            ),
            colour=guild_embed_colour(bot, interaction.guild.id, APP_ACCEPTED_COLOUR),
        )
        q_lines = [f"{i}. {q}" for i, q in enumerate(form["questions"], start=1)]
        embed.add_field(
            name=f"Questions ({len(form['questions'])})",
            value=_format_joined_lines(q_lines),
            inline=False,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @group.command(name="list", description="List all configured staff application forms")
    async def apps_list_cmd(interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not _can_review_applications(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only authorized staff or Mod Managers can view application forms.",
                ephemeral=True,
            )
            return

        store = get_staff_ops_store(bot.db)
        forms = await bot.db.run(store.list_forms, interaction.guild.id, enabled_only=False)
        if not forms:
            await interaction.response.send_message(
                "No application forms configured yet. Use `/applications create` to add one.",
                ephemeral=True,
            )
            return

        lines: list[str] = []
        for f in forms:
            status_tag = "🟢 Open" if f["enabled"] else "🔴 Closed"
            rev_ch = f"<#{f['review_channel_id']}>" if f.get("review_channel_id") else "Not set"
            role_txt = f"<@&{f['accepted_role_id']}>" if f.get("accepted_role_id") else "None"
            url = _application_portal_url(interaction.guild.id, int(f["id"]))
            lines.append(
                f"• **`#{f['id']}` {f['name']}** — {status_tag} • {len(f['questions'])} Qs\n"
                f"  Review: {rev_ch} • Role: {role_txt} • [Web Form]({url})"
            )

        embed = discord.Embed(
            title=f"📋 Application Forms ({len(forms)})",
            description="\n".join(lines)[:4096],
            colour=guild_embed_colour(bot, interaction.guild.id, APP_PENDING_COLOUR),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @group.command(name="toggle", description="Open or close an application form")
    @app_commands.describe(form_id="ID of the application form to toggle")
    async def apps_toggle_cmd(
        interaction: discord.Interaction,
        form_id: int,
    ) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not is_staff_mod_manager(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only Mod Managers or server administrators can toggle application forms.",
                ephemeral=True,
            )
            return

        store = get_staff_ops_store(bot.db)
        updated = await bot.db.run(store.toggle_form, interaction.guild.id, form_id)
        if updated is None:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Application form `#{form_id}` was not found.",
                ephemeral=True,
            )
            return
        state_word = "OPEN (enabled)" if updated["enabled"] else "CLOSED (disabled)"
        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Application form **`#{updated['id']}` ({updated['name']})** is now **{state_word}**.",
            ephemeral=True,
        )

    @group.command(name="delete", description="Permanently delete an application form")
    @app_commands.describe(form_id="ID of the application form to delete")
    async def apps_delete_cmd(
        interaction: discord.Interaction,
        form_id: int,
    ) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not is_staff_mod_manager(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only Mod Managers or server administrators can delete application forms.",
                ephemeral=True,
            )
            return

        store = get_staff_ops_store(bot.db)
        deleted = await bot.db.run(store.delete_form, interaction.guild.id, form_id)
        if not deleted:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Application form `#{form_id}` was not found.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Deleted application form `#{form_id}`.",
            ephemeral=True,
        )

    return group


def register_staff_apps_commands(bot: ErlcBot) -> None:
    """Register `/apply` and `/applications` slash commands on ``bot.tree``."""
    existing = {cmd.name for cmd in bot.tree.get_commands()}
    if "apply" not in existing:
        bot.tree.add_command(build_apply_command(bot))
    if "applications" not in existing:
        bot.tree.add_command(build_applications_group(bot))


# ----------------------------------------------------------------------
# Web Routes for Staff Applications
# ----------------------------------------------------------------------


def _safe_json_for_script(obj: Any) -> str:
    """Serialize JSON safely for embedding inside HTML ``<script>`` tags."""
    raw = json.dumps(obj, ensure_ascii=False)
    return (
        raw.replace("</", "<\\/")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _format_ts_short(ts: float | None) -> str:
    if not ts:
        return "—"
    try:
        dt = datetime.fromtimestamp(float(ts), tz=timezone.utc)
        return dt.strftime("%b %d, %Y %H:%M UTC")
    except (ValueError, OSError, OverflowError):
        return "—"


_STUDIO_CSS = """
<style>
  .vs-wrap { max-width: 1120px; margin: 0 auto; }
  .vs-topbar {
    display: flex; align-items: center; justify-content: space-between;
    gap: 16px; flex-wrap: wrap; margin-bottom: 18px;
  }
  .vs-topbar-left { display: flex; align-items: flex-start; gap: 12px; min-width: 0; }
  .vs-brand-icon {
    width: 38px; height: 38px; border-radius: 10px;
    background: rgba(255,255,255,0.05); border: 1px solid rgba(255,255,255,0.1);
    display: flex; align-items: center; justify-content: center; color: #e4e4e7; flex-shrink: 0;
  }
  .vs-crumb-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .vs-crumb { font-size: 18px; font-weight: 700; letter-spacing: -0.02em; color: #f4f4f6; }
  .vs-crumb a { color: #f4f4f6; text-decoration: none; }
  .vs-crumb a:hover { text-decoration: underline; }
  .vs-crumb-sep { color: #6e6e7a; margin: 0 2px; font-weight: 500; }
  .vs-crumb-name { color: #a1a1aa; font-weight: 500; }
  .vs-save-badge {
    display: inline-flex; align-items: center; gap: 6px;
    font-size: 12.5px; font-weight: 550; padding: 3px 10px; border-radius: 999px;
    background: rgba(16,185,129,0.12); color: #34d399; border: 1px solid rgba(16,185,129,0.22);
  }
  .vs-save-badge.is-saving {
    background: rgba(245,158,11,0.12); color: #fbbf24; border-color: rgba(245,158,11,0.25);
  }
  .vs-save-badge.is-error {
    background: rgba(239,68,68,0.12); color: #f87171; border-color: rgba(239,68,68,0.25);
  }
  .vs-open-link {
    display: inline-flex; align-items: center; gap: 6px; margin-top: 4px;
    font-size: 13px; font-weight: 550; color: #10b981; text-decoration: none;
  }
  .vs-open-link:hover { color: #34d399; text-decoration: underline; }
  .vs-share-btn {
    display: inline-flex; align-items: center; gap: 8px; padding: 9px 16px;
    border-radius: 999px; background: #1c1e22; border: 1px solid rgba(255,255,255,0.12);
    color: #f4f4f6; font-size: 13.5px; font-weight: 600; cursor: pointer;
    transition: background .15s, border-color .15s;
  }
  .vs-share-btn:hover { background: #262930; border-color: rgba(255,255,255,0.22); }
  .vs-canvas {
    background: rgba(11, 12, 14, 0.92); border: 1px solid rgba(255,255,255,0.085);
    border-radius: 18px; padding: 24px 20px 44px; min-height: 540px;
  }
  .vs-tabs-wrap { display: flex; justify-content: center; margin-bottom: 24px; }
  .vs-tabs {
    display: inline-flex; align-items: center; gap: 4px; padding: 4px;
    border-radius: 999px; background: #0e1012; border: 1px solid rgba(255,255,255,0.09);
  }
  .vs-tab {
    display: inline-flex; align-items: center; gap: 7px; padding: 8px 18px;
    border-radius: 999px; border: 1px solid transparent; background: transparent;
    color: #a1a1aa; font-size: 13.5px; font-weight: 600; cursor: pointer;
    transition: all .15s;
  }
  .vs-tab:hover { color: #f4f4f6; }
  .vs-tab.is-active {
    background: #1a1d21; color: #ffffff;
    border-color: rgba(16,185,129,0.55); box-shadow: 0 2px 10px rgba(0,0,0,0.35);
  }
  .vs-stack { max-width: 720px; margin: 0 auto; display: flex; flex-direction: column; gap: 16px; }
  .vs-card {
    background: #111315; border: 1px solid rgba(255,255,255,0.09);
    border-radius: 14px; overflow: visible; position: relative;
  }
  .vs-card-accent {
    height: 9px; border-radius: 13px 13px 0 0;
    background: var(--vs-accent, #10b981);
  }
  .vs-card-banner {
    width: 100%; max-height: 190px; object-fit: cover; display: block;
    border-bottom: 1px solid rgba(255,255,255,0.08);
  }
  .vs-card-body { padding: 20px 22px; }
  .vs-inline-title {
    width: 100%; background: transparent; border: none;
    border-bottom: 1px solid rgba(255,255,255,0.14); padding: 4px 0 10px;
    color: #f4f4f6; font-size: 26px; font-weight: 700; letter-spacing: -0.02em;
    outline: none; font-family: inherit;
  }
  .vs-inline-title:focus { border-bottom-color: var(--vs-accent, #10b981); }
  .vs-inline-sub {
    width: 100%; background: transparent; border: none;
    border-bottom: 1px solid rgba(255,255,255,0.1); padding: 8px 0;
    color: #d4d4d8; font-size: 14px; outline: none; font-family: inherit; resize: vertical;
  }
  .vs-inline-sub:focus { border-bottom-color: var(--vs-accent, #10b981); }
  .vs-inline-sub::placeholder, .vs-inline-title::placeholder { color: #5c606a; }
  .vs-accept-row {
    display: inline-flex; align-items: center; gap: 7px; margin-top: 14px;
    font-size: 13.5px; font-weight: 550; color: #10b981;
  }
  .vs-accept-row.is-closed { color: #f87171; }
  .vs-add-wrap { display: flex; justify-content: center; margin: 6px 0; }
  .vs-add-btn {
    width: 40px; height: 40px; border-radius: 50%; border: 1px solid rgba(255,255,255,0.12);
    background: #1f2227; color: #f4f4f6; font-size: 22px; line-height: 1;
    display: inline-flex; align-items: center; justify-content: center; cursor: pointer;
    transition: transform .12s, background .15s, border-color .15s;
  }
  .vs-add-btn:hover { background: #2a2e35; border-color: var(--vs-accent, #10b981); transform: scale(1.05); }
  .vs-q-card {
    background: #111315; border: 1px solid rgba(255,255,255,0.09);
    border-radius: 14px; padding: 10px 20px 16px; position: relative;
    transition: border-color .15s, box-shadow .15s;
  }
  .vs-q-card:focus-within { border-color: rgba(255,255,255,0.18); }
  .vs-q-card.is-dragging { opacity: 0.45; }
  .vs-q-card.is-drag-over { border-color: var(--vs-accent, #10b981); box-shadow: 0 0 0 1px var(--vs-accent, #10b981); }
  .vs-drag-handle {
    display: flex; justify-content: center; padding: 2px 0 8px;
    color: #5c606a; cursor: grab; user-select: none;
  }
  .vs-drag-handle:active { cursor: grabbing; }
  .vs-q-title {
    width: 100%; background: transparent; border: none;
    border-bottom: 1px solid rgba(255,255,255,0.12); padding: 6px 0 8px;
    color: #f4f4f6; font-size: 16.5px; font-weight: 600; outline: none; font-family: inherit;
  }
  .vs-q-title:focus { border-bottom-color: var(--vs-accent, #10b981); }
  .vs-q-desc {
    width: 100%; background: transparent; border: none;
    border-bottom: 1px solid rgba(255,255,255,0.08); padding: 7px 0;
    color: #a1a1aa; font-size: 13px; outline: none; font-family: inherit; margin-top: 4px;
  }
  .vs-q-desc:focus { border-bottom-color: var(--vs-accent, #10b981); }
  .vs-q-preview { margin-top: 12px; }
  .vs-q-ghost-input {
    width: 100%; padding: 9px 12px; border-radius: 9px;
    border: 1px dashed rgba(255,255,255,0.12); background: rgba(255,255,255,0.02);
    color: #6e6e7a; font-size: 13px;
  }
  .vs-opt-list { display: flex; flex-direction: column; gap: 8px; }
  .vs-opt-row { display: flex; align-items: center; gap: 8px; }
  .vs-opt-marker { color: #71717a; font-size: 13px; width: 20px; text-align: center; flex-shrink: 0; }
  .vs-opt-input {
    flex: 1; background: #0c0e10; border: 1px solid rgba(255,255,255,0.1);
    border-radius: 8px; padding: 7px 10px; color: #f4f4f6; font-size: 13.5px; outline: none;
  }
  .vs-opt-input:focus { border-color: var(--vs-accent, #10b981); }
  .vs-opt-del {
    background: transparent; border: none; color: #71717a; cursor: pointer;
    padding: 4px 7px; border-radius: 6px; font-size: 16px;
  }
  .vs-opt-del:hover { color: #f87171; background: rgba(239,68,68,0.1); }
  .vs-add-opt-btn {
    align-self: flex-start; margin-top: 4px; background: transparent;
    border: 1px dashed rgba(255,255,255,0.16); color: #a1a1aa; font-size: 12.5px;
    padding: 5px 11px; border-radius: 8px; cursor: pointer;
  }
  .vs-add-opt-btn:hover { color: #f4f4f6; border-color: rgba(255,255,255,0.3); }
  .vs-scale-cfg { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
  .vs-scale-cfg select, .vs-scale-cfg input {
    background: #0c0e10; border: 1px solid rgba(255,255,255,0.11);
    color: #f4f4f6; border-radius: 8px; padding: 6px 10px; font-size: 13px; outline: none;
  }
  .vs-q-footer {
    display: flex; align-items: center; justify-content: space-between;
    gap: 10px; flex-wrap: wrap; margin-top: 16px; padding-top: 12px;
    border-top: 1px solid rgba(255,255,255,0.06);
  }
  .vs-q-actions { display: flex; align-items: center; gap: 6px; }
  .vs-icon-btn {
    width: 32px; height: 32px; border-radius: 50%; border: 1px solid transparent;
    background: rgba(255,255,255,0.04); color: #d4d4d8;
    display: inline-flex; align-items: center; justify-content: center; cursor: pointer;
    transition: background .15s, color .15s;
  }
  .vs-icon-btn:hover { background: rgba(255,255,255,0.1); color: #ffffff; }
  .vs-icon-btn.is-danger { color: #f87171; background: rgba(239,68,68,0.1); }
  .vs-icon-btn.is-danger:hover { background: rgba(239,68,68,0.2); }
  .vs-divider-v { width: 1px; height: 22px; background: rgba(255,255,255,0.1); margin: 0 4px; }
  .vs-req-btn {
    display: inline-flex; align-items: center; gap: 7px; padding: 5px 10px;
    border-radius: 999px; border: 1px solid transparent; background: transparent;
    color: #a1a1aa; font-size: 13px; font-weight: 550; cursor: pointer;
  }
  .vs-req-btn.is-on { color: #f4f4f6; }
  .vs-req-dot {
    width: 18px; height: 18px; border-radius: 50%; border: 1.5px solid #52525b;
    display: inline-flex; align-items: center; justify-content: center; font-size: 11px;
  }
  .vs-req-btn.is-on .vs-req-dot { background: #10b981; border-color: #10b981; color: #052e16; font-weight: 800; }
  .vs-type-dd { position: relative; }
  .vs-type-trigger {
    display: inline-flex; align-items: center; justify-content: space-between; gap: 10px;
    min-width: 168px; padding: 7px 13px; border-radius: 999px;
    background: #14171a; border: 1px solid rgba(16,185,129,0.5);
    color: #f4f4f6; font-size: 13px; font-weight: 550; cursor: pointer;
  }
  .vs-type-trigger:hover { background: #1a1e23; }
  .vs-type-menu {
    display: none; position: absolute; right: 0; bottom: calc(100% + 6px); z-index: 60;
    min-width: 210px; max-height: 310px; overflow-y: auto; padding: 6px;
    border-radius: 14px; background: #131619; border: 1px solid rgba(255,255,255,0.12);
    box-shadow: 0 18px 46px rgba(0,0,0,0.72);
  }
  .vs-type-dd.is-open .vs-type-menu { display: block; }
  .vs-type-opt {
    width: 100%; display: flex; align-items: center; justify-content: space-between;
    gap: 10px; padding: 8px 11px; border: none; border-radius: 9px;
    background: transparent; color: #e4e4e7; font-size: 13px; font-weight: 500;
    cursor: pointer; text-align: left;
  }
  .vs-type-opt:hover { background: rgba(255,255,255,0.07); }
  .vs-type-opt.is-selected { color: #34d399; background: rgba(16,185,129,0.1); }
  .vs-type-opt-l { display: inline-flex; align-items: center; gap: 9px; }

  /* Toggle Switch */
  .vs-switch {
    position: relative; display: inline-flex; align-items: center; gap: 10px; cursor: pointer;
  }
  .vs-switch input { position: absolute; opacity: 0; width: 0; height: 0; }
  .vs-switch-track {
    width: 38px; height: 22px; border-radius: 999px; background: #27272a;
    border: 1px solid rgba(255,255,255,0.12); position: relative; transition: background .16s;
    flex-shrink: 0;
  }
  .vs-switch-track::after {
    content: ""; position: absolute; top: 2px; left: 2px; width: 16px; height: 16px;
    border-radius: 50%; background: #e4e4e7; transition: transform .16s;
  }
  .vs-switch input:checked + .vs-switch-track { background: #10b981; border-color: #10b981; }
  .vs-switch input:checked + .vs-switch-track::after { transform: translateX(16px); background: #ffffff; }

  /* Responses Tab */
  .vs-resp-filters {
    display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px;
    margin-top: 16px; padding: 5px; border-radius: 999px;
    background: #0b0d0f; border: 1px solid rgba(255,255,255,0.08);
  }
  .vs-resp-pill {
    display: inline-flex; align-items: center; justify-content: center; gap: 8px;
    padding: 8px 12px; border-radius: 999px; border: none; background: transparent;
    color: #a1a1aa; font-size: 13.5px; font-weight: 600; cursor: pointer;
  }
  .vs-resp-pill.is-active { background: #1f2227; color: #ffffff; }
  .vs-count-pill {
    font-size: 11.5px; font-weight: 700; padding: 1px 8px; border-radius: 999px;
  }
  .vs-count-pending { background: rgba(245,158,11,0.18); color: #fbbf24; }
  .vs-count-approved { background: rgba(16,185,129,0.18); color: #34d399; }
  .vs-count-denied { background: rgba(239,68,68,0.18); color: #f87171; }
  .vs-empty-box {
    text-align: center; padding: 48px 20px; color: #a1a1aa;
  }
  .vs-empty-box h3 { color: #f4f4f6; margin: 10px 0 6px; font-size: 17px; }
  .vs-empty-box p { margin: 0 0 18px; font-size: 13.5px; color: #71717a; }
  .vs-btn-dark {
    display: inline-flex; align-items: center; justify-content: center; gap: 8px;
    padding: 9px 16px; border-radius: 10px; background: #1c1f24;
    border: 1px solid rgba(255,255,255,0.11); color: #f4f4f6;
    font-size: 13.5px; font-weight: 600; cursor: pointer; text-decoration: none;
  }
  .vs-btn-dark:hover { background: #262a31; border-color: rgba(255,255,255,0.2); }
  .vs-btn-emerald {
    display: inline-flex; align-items: center; justify-content: center; gap: 8px;
    padding: 9px 18px; border-radius: 10px;
    background: linear-gradient(180deg, #10b981 0%, #059669 100%);
    border: 1px solid rgba(52,211,153,0.4); color: #ffffff;
    font-size: 13.5px; font-weight: 650; cursor: pointer; text-decoration: none;
  }
  .vs-btn-emerald:hover { filter: brightness(1.08); }
  .vs-btn-danger {
    display: inline-flex; align-items: center; justify-content: center; gap: 7px;
    padding: 8px 14px; border-radius: 10px; background: rgba(239,68,68,0.14);
    border: 1px solid rgba(239,68,68,0.35); color: #fca5a5;
    font-size: 13px; font-weight: 600; cursor: pointer;
  }
  .vs-btn-danger:hover { background: rgba(239,68,68,0.24); }
  .vs-btn-amber {
    display: inline-flex; align-items: center; justify-content: center; gap: 7px;
    padding: 8px 14px; border-radius: 10px; background: rgba(245,158,11,0.14);
    border: 1px solid rgba(245,158,11,0.35); color: #fcd34d;
    font-size: 13px; font-weight: 600; cursor: pointer;
  }
  .vs-btn-amber:hover { background: rgba(245,158,11,0.24); }
  .vs-resp-card {
    background: #111315; border: 1px solid rgba(255,255,255,0.09);
    border-radius: 14px; padding: 18px 20px;
  }
  .vs-resp-head {
    display: flex; justify-content: space-between; align-items: flex-start;
    gap: 12px; flex-wrap: wrap; padding-bottom: 12px;
    border-bottom: 1px solid rgba(255,255,255,0.07);
  }
  .vs-qa-list { display: flex; flex-direction: column; gap: 10px; margin-top: 12px; }
  .vs-qa-item {
    background: #0c0e10; border: 1px solid rgba(255,255,255,0.06);
    border-radius: 10px; padding: 10px 12px;
  }
  .vs-qa-q { font-size: 12.5px; color: #a1a1aa; font-weight: 600; margin-bottom: 4px; }
  .vs-qa-a { font-size: 13.5px; color: #f4f4f6; white-space: pre-wrap; word-break: break-word; }
  .vs-review-bar {
    display: flex; flex-wrap: wrap; gap: 8px; align-items: center;
    margin-top: 14px; padding-top: 12px; border-top: 1px solid rgba(255,255,255,0.07);
  }
  .vs-review-note {
    flex: 1; min-width: 200px; background: #0b0d0f; border: 1px solid rgba(255,255,255,0.11);
    border-radius: 9px; padding: 8px 11px; color: #f4f4f6; font-size: 13px; outline: none;
  }
  .vs-review-note:focus { border-color: var(--vs-accent, #10b981); }

  /* Settings Tab & Discord Pickers */
  .vs-settings-card {
    background: #111315; border: 1px solid rgba(255,255,255,0.09);
    border-radius: 14px; padding: 20px 22px; display: flex; flex-direction: column; gap: 16px;
  }
  .vs-settings-card h3 { margin: 0; font-size: 16px; color: #f4f4f6; }
  .vs-settings-sub { margin: 3px 0 0; font-size: 13px; color: #71717a; }
  .vs-setting-row {
    display: flex; flex-direction: column; gap: 6px;
  }
  .vs-setting-toggle {
    display: flex; align-items: flex-start; gap: 12px;
  }
  .vs-setting-label { font-size: 13.5px; font-weight: 600; color: #f4f4f6; }
  .vs-setting-help { font-size: 12px; color: #71717a; margin-top: 2px; }
  .vs-select, .vs-text-input, .vs-textarea {
    width: 100%; background: #0c0e10; border: 1px solid rgba(255,255,255,0.11);
    border-radius: 10px; padding: 9px 12px; color: #f4f4f6; font-size: 13.5px;
    font-family: inherit; outline: none;
  }
  .vs-select:focus, .vs-text-input:focus, .vs-textarea:focus { border-color: var(--vs-accent, #10b981); }
  .vs-subhead {
    font-size: 12.5px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.06em;
    color: #a1a1aa; padding-top: 6px; border-top: 1px solid rgba(255,255,255,0.07);
  }
  .vs-role-picker { position: relative; }
  .vs-role-box {
    min-height: 42px; padding: 6px 10px; border-radius: 10px;
    background: #0c0e10; border: 1px solid rgba(255,255,255,0.11);
    display: flex; flex-wrap: wrap; align-items: center; gap: 6px; cursor: pointer;
  }
  .vs-role-box:focus-within { border-color: var(--vs-accent, #10b981); }
  .vs-role-chip {
    display: inline-flex; align-items: center; gap: 6px; padding: 3px 8px;
    border-radius: 999px; background: rgba(255,255,255,0.08);
    border: 1px solid rgba(255,255,255,0.12); font-size: 12.5px; color: #f4f4f6;
  }
  .vs-role-dot { width: 9px; height: 9px; border-radius: 50%; flex-shrink: 0; }
  .vs-role-chip button {
    background: none; border: none; color: #a1a1aa; cursor: pointer; padding: 0 2px; font-size: 14px;
  }
  .vs-role-chip button:hover { color: #f87171; }
  .vs-role-search {
    flex: 1; min-width: 110px; background: transparent; border: none; outline: none;
    color: #f4f4f6; font-size: 13px; padding: 3px 2px;
  }
  .vs-role-menu {
    display: none; position: absolute; left: 0; right: 0; top: calc(100% + 5px); z-index: 70;
    max-height: 220px; overflow-y: auto; padding: 6px; border-radius: 12px;
    background: #131619; border: 1px solid rgba(255,255,255,0.13);
    box-shadow: 0 16px 40px rgba(0,0,0,0.72);
  }
  .vs-role-picker.is-open .vs-role-menu { display: block; }
  .vs-role-opt {
    width: 100%; display: flex; align-items: center; justify-content: space-between;
    gap: 8px; padding: 7px 10px; border: none; border-radius: 8px;
    background: transparent; color: #e4e4e7; font-size: 13px; cursor: pointer; text-align: left;
  }
  .vs-role-opt:hover { background: rgba(255,255,255,0.07); }
  .vs-role-opt.is-selected { background: rgba(16,185,129,0.12); color: #34d399; }
  .vs-role-opt-l { display: inline-flex; align-items: center; gap: 8px; }

  /* Modals (Create Application & Manage Application Access / Share) */
  .vs-modal-backdrop {
    display: none; position: fixed; inset: 0; z-index: 120;
    background: rgba(0,0,0,0.72); backdrop-filter: blur(6px);
    align-items: center; justify-content: center; padding: 16px;
  }
  .vs-modal-backdrop.is-open { display: flex; }
  .vs-modal {
    width: 100%; max-width: 480px; background: #111315;
    border: 1px solid rgba(255,255,255,0.12); border-radius: 18px;
    box-shadow: 0 28px 80px rgba(0,0,0,0.85); padding: 22px; position: relative;
  }
  .vs-modal-head {
    display: flex; align-items: center; justify-content: space-between; margin-bottom: 16px;
  }
  .vs-modal-head h2 { margin: 0; font-size: 19px; color: #f4f4f6; }
  .vs-modal-close {
    background: transparent; border: none; color: #a1a1aa; font-size: 20px;
    cursor: pointer; padding: 4px 8px; border-radius: 8px;
  }
  .vs-modal-close:hover { color: #ffffff; background: rgba(255,255,255,0.08); }
  .vs-rich-dd { position: relative; }
  .vs-rich-trigger {
    width: 100%; display: flex; align-items: center; justify-content: space-between;
    gap: 10px; padding: 11px 14px; border-radius: 999px;
    background: #0c0e10; border: 1px solid rgba(255,255,255,0.15);
    color: #f4f4f6; font-size: 14px; font-weight: 550; cursor: pointer;
  }
  .vs-rich-menu {
    display: none; position: absolute; left: 0; right: 0; top: calc(100% + 6px); z-index: 90;
    padding: 8px; border-radius: 14px; background: #131619;
    border: 1px solid rgba(255,255,255,0.13); box-shadow: 0 18px 46px rgba(0,0,0,0.78);
  }
  .vs-rich-dd.is-open .vs-rich-menu { display: block; }
  .vs-rich-opt {
    width: 100%; display: flex; align-items: flex-start; justify-content: space-between;
    gap: 10px; padding: 10px 12px; border: none; border-radius: 10px;
    background: transparent; color: #f4f4f6; cursor: pointer; text-align: left;
  }
  .vs-rich-opt:hover { background: rgba(255,255,255,0.07); }
  .vs-rich-opt.is-selected { background: rgba(16,185,129,0.11); }
  .vs-rich-opt-desc { font-size: 12.5px; color: #8b8f99; margin-top: 3px; line-height: 1.4; }
  .vs-shared-row {
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    padding: 8px 10px; border-radius: 10px; background: #0c0e10;
    border: 1px solid rgba(255,255,255,0.08);
  }
  .vs-color-row { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .vs-color-dot {
    width: 24px; height: 24px; border-radius: 50%; border: 2px solid transparent; cursor: pointer;
  }
  .vs-color-dot.is-active { border-color: #ffffff; transform: scale(1.1); }
  .vs-toast {
    position: fixed; right: 20px; bottom: 20px; z-index: 200;
    padding: 10px 16px; border-radius: 12px; background: #181b20;
    border: 1px solid rgba(16,185,129,0.4); color: #f4f4f6; font-size: 13.5px;
    font-weight: 550; box-shadow: 0 12px 32px rgba(0,0,0,0.6);
    opacity: 0; pointer-events: none; transition: opacity .2s;
  }
  .vs-toast.is-show { opacity: 1; }
  .vs-scale-group { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-top: 6px; }
  .vs-scale-pill {
    display: inline-flex; flex-direction: column; align-items: center; gap: 4px;
    padding: 8px 13px; border-radius: 10px; background: #0c0e10;
    border: 1px solid rgba(255,255,255,0.12); cursor: pointer; font-size: 13.5px;
  }
  .vs-scale-pill:has(input:checked) {
    border-color: var(--vs-accent, #10b981); background: rgba(16,185,129,0.14); color: #ffffff;
  }
  .vs-choice-card {
    display: flex; align-items: center; gap: 10px; padding: 10px 12px;
    border-radius: 10px; background: #0c0e10; border: 1px solid rgba(255,255,255,0.1);
    cursor: pointer; font-size: 14px;
  }
  .vs-choice-card:has(input:checked) {
    border-color: var(--vs-accent, #10b981); background: rgba(16,185,129,0.11);
  }
  .vs-forms-grid {
    display: grid; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); gap: 16px;
  }
  .vs-form-card {
    background: #111315; border: 1px solid rgba(255,255,255,0.09);
    border-radius: 14px; overflow: hidden; display: flex; flex-direction: column;
  }
  .vs-form-card-body { padding: 18px; display: flex; flex-direction: column; gap: 12px; flex: 1; }
  .vs-type-badge {
    display: inline-flex; align-items: center; gap: 5px; font-size: 11.5px; font-weight: 600;
    padding: 3px 9px; border-radius: 999px; background: rgba(255,255,255,0.07); color: #d4d4d8;
  }
  .vs-err-text { color: #f87171; font-size: 12.5px; margin-top: 5px; display: none; }
  .vs-err-text.is-show { display: block; }
  .vs-hidden { display: none !important; }
</style>
"""


def _render_channel_select_options(
    channels: list[dict[str, Any]],
    selected_id: str | None,
    *,
    placeholder: str = "Select Channel...",
) -> str:
    opts = [f'<option value="">{html.escape(placeholder)}</option>']
    seen: set[str] = set()
    for ch in channels:
        cid = str(ch["id"])
        seen.add(cid)
        prefix = "📢 #" if ch.get("is_news") else "#"
        cat = f" ({ch['category']})" if ch.get("category") else ""
        sel = " selected" if selected_id and str(selected_id) == cid else ""
        opts.append(
            f'<option value="{html.escape(cid)}"{sel}>{html.escape(prefix + str(ch["name"]) + cat)}</option>'
        )
    if selected_id and str(selected_id) not in seen:
        opts.append(
            f'<option value="{html.escape(str(selected_id))}" selected>#unknown-channel ({html.escape(str(selected_id))})</option>'
        )
    return "".join(opts)


def _render_role_multiselect_html(
    field_key: str,
    label: str,
    help_text: str,
    roles: list[dict[str, Any]],
    selected_ids: list[str],
    *,
    disabled: bool = False,
) -> str:
    selected_set = set(selected_ids)
    role_map = {str(r["id"]): r for r in roles}
    chips: list[str] = []
    for rid in selected_ids:
        r = role_map.get(str(rid))
        rname = f"@{r['name']}" if r else f"@role-{rid}"
        rcolor = r["color"] if r else "#99aab5"
        rm_btn = (
            ""
            if disabled
            else f'<button type="button" data-remove-role="{html.escape(str(rid))}" aria-label="Remove">×</button>'
        )
        chips.append(
            f'<span class="vs-role-chip" data-chip-id="{html.escape(str(rid))}">'
            f'<span class="vs-role-dot" style="background:{html.escape(rcolor)};"></span>'
            f'{html.escape(rname)}{rm_btn}</span>'
        )
    menu_opts: list[str] = []
    for r in roles:
        rid = str(r["id"])
        sel_cls = " is-selected" if rid in selected_set else ""
        check = "✓" if rid in selected_set else ""
        menu_opts.append(
            f'<button type="button" class="vs-role-opt{sel_cls}" data-role-id="{html.escape(rid)}" '
            f'data-role-name="{html.escape(r["name"].lower())}">'
            f'<span class="vs-role-opt-l"><span class="vs-role-dot" style="background:{html.escape(r["color"])};"></span>'
            f'@{html.escape(r["name"])}</span><span class="vs-role-chk">{check}</span></button>'
        )
    if not menu_opts:
        menu_opts.append('<div class="muted" style="padding:8px 10px;font-size:12.5px;">No assignable server roles found.</div>')
    dis_attr = " disabled" if disabled else ""
    return f"""
    <div class="vs-setting-row">
      <div class="vs-setting-label">{html.escape(label)}</div>
      <div class="vs-setting-help">{html.escape(help_text)}</div>
      <div class="vs-role-picker" data-role-picker="{html.escape(field_key)}">
        <div class="vs-role-box">
          {"".join(chips)}
          <input type="text" class="vs-role-search" placeholder="Select Roles..."{dis_attr}>
        </div>
        <div class="vs-role-menu">{"".join(menu_opts)}</div>
      </div>
    </div>
    """


def _render_public_apply_form_html(
    guild: discord.Guild,
    form: dict[str, Any],
    session: DashboardSession,
    *,
    error_msg: str = "",
    prefill: dict[int, Any] | None = None,
) -> str:
    settings = _as_dict(form.get("settings"))
    accent = _normalize_accent_color(settings.get("accent_color"))
    banner_url = safe_http_url(str(settings.get("banner_url") or ""))
    banner_html = (
        f'<img class="vs-card-banner" src="{html.escape(banner_url)}" alt="">'
        if banner_url
        else ""
    )
    err_html = (
        f'<div class="alert" style="margin-bottom:14px;">{html.escape(error_msg)}</div>'
        if error_msg
        else ""
    )
    desc_html = (
        f'<p class="muted" style="margin:8px 0 0;font-size:14px;">{html.escape(form["description"])}</p>'
        if form.get("description")
        else ""
    )
    ft_label = FORM_TYPE_LABELS.get(str(form.get("form_type") or "application"), "Application")
    q_items: list[dict[str, Any]] = list(form.get("question_items") or [])
    if not q_items and form.get("questions"):
        q_items = normalize_question_items(form["questions"])

    fields_html: list[str] = []
    for idx, q in enumerate(q_items):
        q_title = str(q.get("title") or f"Question {idx + 1}")
        q_desc = str(q.get("description") or "")
        q_type = str(q.get("type") or "short_text")
        q_req = bool(q.get("required", True))
        req_star = ' <span style="color:#f87171;">*</span>' if q_req else ""
        req_attr = " required" if q_req else ""
        q_desc_html = (
            f'<div class="muted" style="font-size:12.5px;margin-top:3px;">{html.escape(q_desc)}</div>'
            if q_desc
            else ""
        )
        raw_val = (prefill or {}).get(idx, "")
        val_str = str(raw_val) if not isinstance(raw_val, list) else ""
        val_list = set(raw_val) if isinstance(raw_val, list) else {val_str}

        control_html = ""
        if q_type == "short_text":
            control_html = (
                f'<input class="vs-text-input" type="text" id="q_{idx}" name="q_{idx}" '
                f'maxlength="{MAX_ANSWER_LENGTH}" value="{html.escape(val_str)}" placeholder="Your answer"{req_attr}>'
            )
        elif q_type == "paragraph":
            control_html = (
                f'<textarea class="vs-textarea" id="q_{idx}" name="q_{idx}" rows="4" '
                f'maxlength="{MAX_ANSWER_LENGTH}" placeholder="Your answer"{req_attr}>{html.escape(val_str)}</textarea>'
            )
        elif q_type == "number":
            control_html = (
                f'<input class="vs-text-input" type="number" step="any" id="q_{idx}" name="q_{idx}" '
                f'value="{html.escape(val_str)}" placeholder="Enter a number"{req_attr}>'
            )
        elif q_type == "multiple_choice":
            opts = list(q.get("options") or ["Option 1"])
            radios = []
            for o_idx, opt in enumerate(opts):
                chk = " checked" if val_str == opt else ""
                r_req = req_attr if o_idx == 0 else ""
                radios.append(
                    f'<label class="vs-choice-card"><input type="radio" name="q_{idx}" '
                    f'value="{html.escape(opt)}"{chk}{r_req}><span>{html.escape(opt)}</span></label>'
                )
            control_html = f'<div style="display:flex;flex-direction:column;gap:8px;">{"".join(radios)}</div>'
        elif q_type == "checkbox":
            opts = list(q.get("options") or ["Option 1"])
            checks = []
            for opt in opts:
                chk = " checked" if opt in val_list else ""
                checks.append(
                    f'<label class="vs-choice-card"><input type="checkbox" name="q_{idx}" '
                    f'value="{html.escape(opt)}"{chk}><span>{html.escape(opt)}</span></label>'
                )
            control_html = f'<div style="display:flex;flex-direction:column;gap:8px;">{"".join(checks)}</div>'
        elif q_type == "dropdown":
            opts = list(q.get("options") or ["Option 1"])
            opt_tags = ['<option value="">Select an option...</option>']
            for opt in opts:
                sel = " selected" if val_str == opt else ""
                opt_tags.append(f'<option value="{html.escape(opt)}"{sel}>{html.escape(opt)}</option>')
            control_html = f'<select class="vs-select" id="q_{idx}" name="q_{idx}"{req_attr}>{"".join(opt_tags)}</select>'
        elif q_type == "linear_scale":
            s_min = int(q.get("scale_min", 1))
            s_max = int(q.get("scale_max", 5))
            min_lbl = str(q.get("scale_min_label") or "")
            max_lbl = str(q.get("scale_max_label") or "")
            pills = []
            for n in range(s_min, s_max + 1):
                chk = " checked" if val_str == str(n) else ""
                r_req = req_attr if n == s_min else ""
                pills.append(
                    f'<label class="vs-scale-pill"><input type="radio" name="q_{idx}" value="{n}"{chk}{r_req}><span>{n}</span></label>'
                )
            min_span = f'<span class="muted" style="font-size:12.5px;">{html.escape(min_lbl)}</span>' if min_lbl else ""
            max_span = f'<span class="muted" style="font-size:12.5px;">{html.escape(max_lbl)}</span>' if max_lbl else ""
            control_html = f'<div class="vs-scale-group">{min_span}{"".join(pills)}{max_span}</div>'
        elif q_type == "date":
            control_html = (
                f'<input class="vs-text-input" type="date" id="q_{idx}" name="q_{idx}" '
                f'value="{html.escape(val_str)}"{req_attr}>'
            )
        elif q_type == "time":
            control_html = (
                f'<input class="vs-text-input" type="time" id="q_{idx}" name="q_{idx}" '
                f'value="{html.escape(val_str)}"{req_attr}>'
            )
        else:
            control_html = (
                f'<textarea class="vs-textarea" id="q_{idx}" name="q_{idx}" rows="4" '
                f'maxlength="{MAX_ANSWER_LENGTH}"{req_attr}>{html.escape(val_str)}</textarea>'
            )

        fields_html.append(
            f"""
            <div class="vs-card" style="padding:18px 20px;">
              <label for="q_{idx}" style="display:block;font-size:15px;font-weight:600;color:#f4f4f6;">
                {idx + 1}. {html.escape(q_title)}{req_star}
              </label>
              {q_desc_html}
              <div style="margin-top:12px;">{control_html}</div>
            </div>
            """
        )

    if not fields_html:
        fields_html.append(
            '<div class="vs-card" style="padding:20px;color:#a1a1aa;">This form has no questions configured yet.</div>'
        )

    return f"""
    {_STUDIO_CSS}
    <div class="vs-stack" style="--vs-accent:{html.escape(accent)};">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
        <a class="meta-pill" href="/apply/{guild.id}">← All Forms</a>
        <span class="vs-type-badge">{html.escape(ft_label)}</span>
      </div>
      <div class="vs-card">
        <div class="vs-card-accent"></div>
        {banner_html}
        <div class="vs-card-body">
          <h1 style="margin:0;font-size:26px;">{html.escape(form['name'])}</h1>
          <div class="muted" style="font-size:13px;margin-top:6px;">
            {html.escape(guild.name)} • Submitting as <strong>{html.escape(session.global_name)}</strong>
          </div>
          {desc_html}
        </div>
      </div>
      {err_html}
      <form method="post" action="/apply/{guild.id}/{form['id']}" style="display:flex;flex-direction:column;gap:14px;">
        <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
        {"".join(fields_html)}
        <div style="display:flex;justify-content:flex-end;margin-top:4px;">
          <button class="vs-btn-emerald" type="submit" style="padding:11px 24px;">Submit {html.escape(ft_label)}</button>
        </div>
      </form>
    </div>
    """


def _render_applications_overview_html(
    guild: discord.Guild,
    forms: list[dict[str, Any]],
    submissions: list[dict[str, Any]],
    counts_by_form: dict[int, dict[str, int]],
    *,
    session: DashboardSession,
    is_manager: bool,
    base_url: str,
) -> str:
    guild_id = guild.id
    forms_by_id = {int(f["id"]): f for f in forms}
    base_clean = base_url.rstrip("/")

    form_cards: list[str] = []
    for f in forms:
        fid = int(f["id"])
        settings = _as_dict(f.get("settings"))
        accent = _normalize_accent_color(settings.get("accent_color"))
        ft_label = FORM_TYPE_LABELS.get(str(f.get("form_type") or "application"), "Application")
        c = counts_by_form.get(
            fid, {"total": 0, "pending": 0, "interview": 0, "accepted": 0, "denied": 0}
        )
        pending_total = c["pending"] + c["interview"]
        status_pill = (
            '<span class="pill pill-open">Accepting Responses</span>'
            if f["enabled"]
            else '<span class="pill">Closed</span>'
        )
        desc_html = (
            f'<p class="muted" style="font-size:13px;margin:0;line-height:1.45;">{html.escape(_truncate(f["description"], 120))}</p>'
            if f.get("description")
            else '<p class="muted" style="font-size:13px;margin:0;">No description set.</p>'
        )
        public_link = f"{base_clean}/apply/{guild_id}/{fid}"
        toggle_btn = (
            f'<button class="vs-btn-dark" style="padding:6px 11px;font-size:12.5px;" type="button" '
            f'data-toggle-form="{fid}">{"Close" if f["enabled"] else "Open"}</button>'
            if is_manager
            else ""
        )
        form_cards.append(
            f"""
            <div class="vs-form-card" style="--vs-accent:{html.escape(accent)};">
              <div class="vs-card-accent"></div>
              <div class="vs-form-card-body">
                <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
                  <span class="vs-type-badge">{html.escape(ft_label)}</span>
                  {status_pill}
                </div>
                <div>
                  <div style="font-size:17px;font-weight:700;color:#f4f4f6;">{html.escape(f['name'])}</div>
                  {desc_html}
                </div>
                <div class="pills" style="margin-top:auto;">
                  <span class="pill">{len(f['questions'])} Qs</span>
                  <span class="pill">{c['total']} Response{"s" if c['total'] != 1 else ""}</span>
                  <span class="pill" style="color:#fbbf24;">{pending_total} Pending</span>
                  <span class="pill" style="color:#34d399;">{c['accepted']} Approved</span>
                </div>
                <div style="display:flex;gap:8px;flex-wrap:wrap;padding-top:8px;border-top:1px solid rgba(255,255,255,0.07);">
                  <a class="vs-btn-emerald" style="padding:7px 13px;font-size:12.5px;flex:1;" href="/dashboard/{guild_id}/applications/{fid}">Edit Form</a>
                  <button class="vs-btn-dark" style="padding:7px 11px;font-size:12.5px;" type="button" data-copy-link="{html.escape(public_link)}">Copy Link</button>
                  <a class="vs-btn-dark" style="padding:7px 11px;font-size:12.5px;" href="/apply/{guild_id}/{fid}" target="_blank" rel="noopener noreferrer">Open ↗</a>
                  {toggle_btn}
                </div>
              </div>
            </div>
            """
        )

    forms_grid = (
        f'<div class="vs-forms-grid">{"".join(form_cards)}</div>'
        if form_cards
        else (
            '<div class="vs-card vs-empty-box">'
            '<h3>No forms or applications yet</h3>'
            '<p>Create your first Vector application, form, or ER:LC ban appeal to get started.</p>'
            + (
                '<button class="vs-btn-emerald" type="button" id="vs-empty-create-btn">+ Create Application</button>'
                if is_manager
                else ""
            )
            + "</div>"
        )
    )

    sub_rows: list[str] = []
    for s in submissions:
        f_obj = forms_by_id.get(int(s["form_id"]))
        f_name = str(f_obj["name"]) if f_obj else f"Form #{s['form_id']}"
        status_val = str(s["status"]).lower()
        badge = APP_STATUS_BADGES.get(status_val, status_val.title())
        note_html = html.escape(s["review_note"]) if s.get("review_note") else "—"
        sub_rows.append(
            f"""
            <tr>
              <td><a href="/dashboard/{guild_id}/applications/{s['form_id']}#responses" style="font-weight:700;">#{s['id']}</a></td>
              <td>{html.escape(f_name)}</td>
              <td>{html.escape(s['username'])} <span class="muted">({html.escape(s['user_id'])})</span></td>
              <td><span class="pill">{html.escape(badge)}</span></td>
              <td class="muted">{note_html}</td>
            </tr>
            """
        )
    subs_table = (
        f"""
        <div class="table-wrap">
          <table>
            <thead><tr><th>ID</th><th>Form</th><th>Applicant</th><th>Status</th><th>Note</th></tr></thead>
            <tbody>{"".join(sub_rows)}</tbody>
          </table>
        </div>
        """
        if sub_rows
        else '<div class="empty">No applications submitted yet.</div>'
    )

    create_btn = (
        '<button class="vs-btn-emerald" type="button" id="vs-open-create-btn">+ Create Application</button>'
        if is_manager
        else ""
    )

    create_modal_html = ""
    if is_manager:
        create_modal_html = """
        <div class="vs-modal-backdrop" id="vs-create-modal" aria-hidden="true">
          <div class="vs-modal" role="dialog" aria-modal="true" aria-labelledby="vs-create-modal-title">
            <div class="vs-modal-head">
              <h2 id="vs-create-modal-title">Create Application</h2>
              <button type="button" class="vs-modal-close" id="vs-create-close" aria-label="Close">×</button>
            </div>
            <form id="vs-create-form" novalidate style="display:flex;flex-direction:column;gap:16px;">
              <div>
                <label class="vs-setting-label" for="vs-new-name">Name <span style="color:#f87171;">*</span></label>
                <input class="vs-text-input" style="margin-top:7px;border-radius:999px;padding:11px 16px;" type="text" id="vs-new-name" name="name" placeholder="Staff application" maxlength="100">
                <div class="vs-err-text" id="vs-name-err">Form name cannot be empty</div>
              </div>
              <div>
                <label class="vs-setting-label">Type <span style="color:#f87171;">*</span></label>
                <div class="vs-rich-dd" id="vs-type-dd" style="margin-top:7px;">
                  <input type="hidden" name="form_type" id="vs-new-type" value="application">
                  <button type="button" class="vs-rich-trigger" id="vs-type-trigger">
                    <span style="display:inline-flex;align-items:center;gap:9px;" id="vs-type-trigger-label">
                      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="8" y="2" width="8" height="4" rx="1"/><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/><path d="m9 14 2 2 4-4"/></svg>
                      Application
                    </span>
                    <span style="color:#8b8f99;">↕</span>
                  </button>
                  <div class="vs-rich-menu" id="vs-type-menu">
                    <button type="button" class="vs-rich-opt is-selected" data-ft="application">
                      <div style="display:flex;gap:10px;align-items:flex-start;">
                        <svg width="18" height="18" style="margin-top:2px;flex-shrink:0;" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="8" y="2" width="8" height="4" rx="1"/><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/><path d="m9 14 2 2 4-4"/></svg>
                        <div>
                          <div style="font-weight:650;font-size:14px;">Application</div>
                          <div class="vs-rich-opt-desc">A form with application features to approve, deny, and stage responses.</div>
                        </div>
                      </div>
                      <span class="vs-ft-chk" style="color:#34d399;">✓</span>
                    </button>
                    <button type="button" class="vs-rich-opt" data-ft="form">
                      <div style="display:flex;gap:10px;align-items:flex-start;">
                        <svg width="18" height="18" style="margin-top:2px;flex-shrink:0;" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="5" width="18" height="14" rx="2"/><path d="M7 10h10M7 14h6"/></svg>
                        <div>
                          <div style="font-weight:650;font-size:14px;">Form</div>
                          <div class="vs-rich-opt-desc">A Vector form used to collect responses. Does not include features to approve, deny, or stage responses.</div>
                        </div>
                      </div>
                      <span class="vs-ft-chk" style="color:#34d399;"></span>
                    </button>
                    <button type="button" class="vs-rich-opt" data-ft="ban_appeal">
                      <div style="display:flex;gap:10px;align-items:flex-start;">
                        <svg width="18" height="18" style="margin-top:2px;flex-shrink:0;" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="m14 13-7.5 7.5c-.83.83-2.17.83-3 0 0 0 0 0 0 0a2.12 2.12 0 0 1 0-3L11 10"/><path d="m16 16 6-6"/><path d="m8 8 6-6"/><path d="m9 7 8 8"/><path d="m21 11-8-8"/></svg>
                        <div>
                          <div style="font-weight:650;font-size:14px;">ER:LC Ban Appeal</div>
                          <div class="vs-rich-opt-desc">A form for users to appeal their ban from your ER:LC server. Has features to approve, deny, and stage appeals.</div>
                        </div>
                      </div>
                      <span class="vs-ft-chk" style="color:#34d399;"></span>
                    </button>
                  </div>
                </div>
              </div>
              <div style="display:flex;gap:10px;justify-content:flex-end;margin-top:6px;">
                <button type="button" class="vs-btn-dark" id="vs-create-cancel">Cancel</button>
                <button type="submit" class="vs-btn-emerald" id="vs-create-submit">Create Application</button>
              </div>
            </form>
          </div>
        </div>
        """

    overview_js = f"""
    <div class="vs-toast" id="vs-toast"></div>
    <script>
    (function() {{
      const csrf = {_safe_json_for_script(session.csrf_token)};
      const guildId = {_safe_json_for_script(str(guild_id))};
      const toast = document.getElementById("vs-toast");
      function showToast(msg) {{
        if (!toast) return;
        toast.textContent = msg;
        toast.classList.add("is-show");
        setTimeout(() => toast.classList.remove("is-show"), 2200);
      }}
      document.querySelectorAll("[data-copy-link]").forEach(btn => {{
        btn.addEventListener("click", async () => {{
          const url = btn.getAttribute("data-copy-link") || "";
          try {{ await navigator.clipboard.writeText(url); showToast("Form link copied!"); }}
          catch {{ showToast(url); }}
        }});
      }});
      document.querySelectorAll("[data-toggle-form]").forEach(btn => {{
        btn.addEventListener("click", async () => {{
          const fid = Number(btn.getAttribute("data-toggle-form"));
          const res = await fetch(`/api/dashboard/${{guildId}}/applications/forms`, {{
            method: "POST",
            headers: {{"Content-Type": "application/json", "X-CSRF-Token": csrf}},
            body: JSON.stringify({{action: "toggle", form_id: fid, csrf_token: csrf}})
          }});
          if (res.ok) window.location.reload();
        }});
      }});

      const modal = document.getElementById("vs-create-modal");
      const openBtns = [document.getElementById("vs-open-create-btn"), document.getElementById("vs-empty-create-btn")].filter(Boolean);
      const closeBtns = [document.getElementById("vs-create-close"), document.getElementById("vs-create-cancel")].filter(Boolean);
      const nameInput = document.getElementById("vs-new-name");
      const nameErr = document.getElementById("vs-name-err");
      const typeDd = document.getElementById("vs-type-dd");
      const typeTrigger = document.getElementById("vs-type-trigger");
      const typeHidden = document.getElementById("vs-new-type");
      const typeLabel = document.getElementById("vs-type-trigger-label");

      function openModal() {{
        if (!modal) return;
        modal.classList.add("is-open");
        modal.setAttribute("aria-hidden", "false");
        if (nameErr) nameErr.classList.remove("is-show");
        if (nameInput) {{ nameInput.style.borderColor = ""; nameInput.focus(); }}
      }}
      function closeModal() {{
        if (!modal) return;
        modal.classList.remove("is-open");
        modal.setAttribute("aria-hidden", "true");
        if (typeDd) typeDd.classList.remove("is-open");
      }}
      openBtns.forEach(b => b.addEventListener("click", openModal));
      closeBtns.forEach(b => b.addEventListener("click", closeModal));
      if (modal) {{
        modal.addEventListener("click", e => {{ if (e.target === modal) closeModal(); }});
      }}
      if (typeTrigger && typeDd) {{
        typeTrigger.addEventListener("click", () => typeDd.classList.toggle("is-open"));
        typeDd.querySelectorAll("[data-ft]").forEach(opt => {{
          opt.addEventListener("click", () => {{
            const ft = opt.getAttribute("data-ft") || "application";
            if (typeHidden) typeHidden.value = ft;
            const titleText = opt.querySelector("div > div")?.textContent || "Application";
            const svgHtml = opt.querySelector("svg")?.outerHTML || "";
            if (typeLabel) typeLabel.innerHTML = svgHtml + " " + titleText;
            typeDd.querySelectorAll("[data-ft]").forEach(o => {{
              const active = o === opt;
              o.classList.toggle("is-selected", active);
              const chk = o.querySelector(".vs-ft-chk");
              if (chk) chk.textContent = active ? "✓" : "";
            }});
            typeDd.classList.remove("is-open");
          }});
        }});
      }}
      const createForm = document.getElementById("vs-create-form");
      if (createForm) {{
        createForm.addEventListener("submit", async (e) => {{
          e.preventDefault();
          const name = (nameInput?.value || "").trim();
          if (!name) {{
            if (nameErr) nameErr.classList.add("is-show");
            if (nameInput) {{ nameInput.style.borderColor = "#ef4444"; nameInput.focus(); }}
            return;
          }}
          const btn = document.getElementById("vs-create-submit");
          if (btn) btn.disabled = true;
          const res = await fetch(`/api/dashboard/${{guildId}}/applications/forms`, {{
            method: "POST",
            headers: {{"Content-Type": "application/json", "X-CSRF-Token": csrf}},
            body: JSON.stringify({{
              action: "create",
              csrf_token: csrf,
              name: name,
              form_type: typeHidden?.value || "application",
              allow_empty_questions: true
            }})
          }});
          if (res.ok) {{
            const data = await res.json();
            if (data.form && data.form.id) {{
              window.location.href = `/dashboard/${{guildId}}/applications/${{data.form.id}}`;
              return;
            }}
            window.location.reload();
          }} else {{
            if (btn) btn.disabled = false;
            showToast("Failed to create application.");
          }}
        }});
      }}
    }})();
    </script>
    """

    return f"""
    {_STUDIO_CSS}
    <div class="vs-wrap">
      <div style="margin-bottom:16px;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;">
        <a class="meta-pill" href="/dashboard/{guild_id}">← Back to {html.escape(guild.name)} Dashboard</a>
        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
          <a class="vs-btn-dark" href="/apply/{guild_id}" target="_blank" rel="noopener noreferrer">Public Apply Portal ↗</a>
          {create_btn}
        </div>
      </div>
      <div class="section-head" style="margin-top:0;margin-bottom:18px;">
        <div>
          <h1 style="margin:0;">Forms &amp; Applications — {html.escape(guild.name)}</h1>
          <p class="muted" style="margin:4px 0 0;font-size:13.5px;">Design forms, configure Discord role &amp; channel automation, and review submissions in Vector Form Studio.</p>
        </div>
      </div>
      {forms_grid}
      <div class="section-head" style="margin-top:28px;">
        <h2>Recent Submissions ({len(submissions)})</h2>
      </div>
      {subs_table}
    </div>
    {create_modal_html}
    {overview_js}
    """


def _render_form_studio_html(
    guild: discord.Guild,
    form: dict[str, Any],
    submissions: list[dict[str, Any]],
    *,
    channels: list[dict[str, Any]],
    roles: list[dict[str, Any]],
    session: DashboardSession,
    can_edit: bool,
    can_review: bool,
    base_url: str,
) -> str:
    guild_id = guild.id
    form_id = int(form["id"])
    raw_s = form.get("settings")
    settings: dict[str, Any] = (
        raw_s if isinstance(raw_s, dict) else normalize_form_settings({})
    )
    accent = _normalize_accent_color(settings.get("accent_color"))
    public_url = f"{base_url.rstrip('/')}/apply/{guild_id}/{form_id}"
    dis_attr = "" if can_edit else " disabled"
    ro_attr = "" if can_edit else " readonly"

    banner_url = safe_http_url(str(settings.get("banner_url") or ""))
    banner_preview = (
        f'<img id="vs-header-banner" class="vs-card-banner" src="{html.escape(banner_url)}" alt="">'
        if banner_url
        else '<img id="vs-header-banner" class="vs-card-banner vs-hidden" src="" alt="">'
    )

    # Counts for Responses tab
    pending_subs = [s for s in submissions if str(s["status"]).lower() in {"pending", "interview"}]
    approved_subs = [s for s in submissions if str(s["status"]).lower() == "accepted"]
    denied_subs = [s for s in submissions if str(s["status"]).lower() == "denied"]

    review_ch_options = _render_channel_select_options(
        channels, form.get("review_channel_id"), placeholder="Select Channel..."
    )
    results_ch_options = _render_channel_select_options(
        channels, settings.get("results_channel_id"), placeholder="Select Channel..."
    )

    role_pickers_html = "".join(
        [
            _render_role_multiselect_html(
                "give_roles_approve",
                "Give Discord Roles on Approval",
                "What roles should be given to users on approval?",
                roles,
                list(settings.get("give_roles_approve") or []),
                disabled=not can_edit,
            ),
            _render_role_multiselect_html(
                "remove_roles_approve",
                "Remove Discord Roles on Approval",
                "What roles should be removed from users on approval?",
                roles,
                list(settings.get("remove_roles_approve") or []),
                disabled=not can_edit,
            ),
            _render_role_multiselect_html(
                "give_roles_deny",
                "Give Discord Roles on Denial",
                "What roles should be given to users on denial?",
                roles,
                list(settings.get("give_roles_deny") or []),
                disabled=not can_edit,
            ),
            _render_role_multiselect_html(
                "remove_roles_deny",
                "Remove Discord Roles on Denial",
                "What roles should be removed from users on denial?",
                roles,
                list(settings.get("remove_roles_deny") or []),
                disabled=not can_edit,
            ),
            _render_role_multiselect_html(
                "required_roles",
                "Required Roles",
                "Users must have at least one of these Discord roles to submit a response.",
                roles,
                list(settings.get("required_roles") or []),
                disabled=not can_edit,
            ),
            _render_role_multiselect_html(
                "blacklisted_roles",
                "Blacklisted Roles",
                "Users with these Discord roles will not be permitted to submit a response.",
                roles,
                list(settings.get("blacklisted_roles") or []),
                disabled=not can_edit,
            ),
        ]
    )

    # Share modal role search dropdown items (SSR so role names are visible in HTML too)
    share_role_opts = "".join(
        f'<button type="button" class="vs-role-opt" data-share-add-role="{html.escape(str(r["id"]))}" '
        f'data-role-name="{html.escape(r["name"].lower())}">'
        f'<span class="vs-role-opt-l"><span class="vs-role-dot" style="background:{html.escape(r["color"])};"></span>'
        f'@{html.escape(r["name"])}</span><span style="font-size:12px;color:#34d399;">+ Add</span></button>'
        for r in roles
    ) or '<div class="muted" style="padding:8px 10px;font-size:12.5px;">No server roles available.</div>'

    access_cfg = _as_dict(settings.get("access"))
    general_access = str(access_cfg.get("general") or "staff")
    general_role = str(access_cfg.get("general_role") or "reviewer")

    color_presets = ("#10b981", "#3b82f6", "#8b5cf6", "#ec4899", "#f59e0b", "#ef4444", "#06b6d4")
    preset_dots = "".join(
        f'<button type="button" class="vs-color-dot{" is-active" if accent == c else ""}" '
        f'style="background:{c};" data-color-preset="{c}" aria-label="Color {c}"{dis_attr}></button>'
        for c in color_presets
    )

    form_type_val = str(form.get("form_type") or "application")
    ft_options = "".join(
        f'<option value="{ft}"{" selected" if form_type_val == ft else ""}>{html.escape(FORM_TYPE_LABELS[ft])}</option>'
        for ft in VALID_FORM_TYPES
    )

    danger_zone_html = (
        """
        <div class="vs-settings-card" style="border-color:rgba(239,68,68,0.28);">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;">
            <div>
              <h3 style="color:#fca5a5;">Delete Form</h3>
              <p class="vs-settings-sub">Permanently delete this application form. Existing submissions remain archived in SQLite.</p>
            </div>
            <button type="button" class="vs-btn-danger" id="vs-delete-form-btn">Delete Form</button>
          </div>
        </div>
        """
        if can_edit
        else ""
    )

    studio_state = {
        "guildId": str(guild_id),
        "formId": form_id,
        "csrf": session.csrf_token,
        "publicUrl": public_url,
        "canEdit": can_edit,
        "canReview": can_review,
        "channels": channels,
        "roles": roles,
        "form": {
            "id": form_id,
            "name": form["name"],
            "description": form["description"],
            "form_type": form_type_val,
            "enabled": bool(form["enabled"]),
            "submission_message": form["submission_message"],
            "review_channel_id": form.get("review_channel_id") or "",
            "questions": form["question_items"],
            "settings": settings,
        },
        "submissions": [
            {
                "id": int(s["id"]),
                "user_id": str(s["user_id"]),
                "username": str(s["username"]),
                "status": str(s["status"]).lower(),
                "reviewer_id": s.get("reviewer_id"),
                "review_note": str(s.get("review_note") or ""),
                "created_at": _format_ts_short(s.get("created_at")),
                "created_at_ts": float(s.get("created_at") or 0),
                "reviewed_at": _format_ts_short(s.get("reviewed_at")) if s.get("reviewed_at") else "",
                "reviewed_at_ts": float(s.get("reviewed_at") or 0) if s.get("reviewed_at") else None,
                "answers": _normalize_answers(s.get("answers"), list(form.get("questions") or [])),
            }
            for s in submissions
        ],
    }

    accept_cls = "" if form["enabled"] else " is-closed"
    accept_txt = "✓ Accepting Responses" if form["enabled"] else "✕ Not Accepting Responses"

    return f"""
    {_STUDIO_CSS}
    <div class="vs-wrap" id="vs-studio-root" style="--vs-accent:{html.escape(accent)};">
      <!-- Top Studio Header Bar -->
      <div class="vs-topbar">
        <div class="vs-topbar-left">
          <div class="vs-brand-icon" aria-hidden="true">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="8" y="2" width="8" height="4" rx="1"/><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/><path d="M12 11h4"/><path d="M12 16h4"/><path d="M8 11h.01"/><path d="M8 16h.01"/></svg>
          </div>
          <div>
            <div class="vs-crumb-row">
              <div class="vs-crumb">
                <a href="/dashboard/{guild_id}/applications">Forms</a>
                <span class="vs-crumb-sep">/</span>
                <span class="vs-crumb-name" id="vs-crumb-name">{html.escape(form['name'])}</span>
              </div>
              <span class="vs-save-badge" id="vs-save-badge">✓ Up to date</span>
            </div>
            <a class="vs-open-link" href="/apply/{guild_id}/{form_id}" target="_blank" rel="noopener noreferrer">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M15 3h6v6"/><path d="M10 14 21 3"/><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/></svg>
              Open form submission page
            </a>
          </div>
        </div>
        <div style="display:flex;align-items:center;gap:10px;">
          <button type="button" class="vs-share-btn" id="vs-open-share-btn">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><line x1="19" y1="8" x2="19" y2="14"/><line x1="22" y1="11" x2="16" y2="11"/></svg>
            Share
          </button>
        </div>
      </div>

      <!-- Main Form Studio Canvas -->
      <div class="vs-canvas">
        <div class="vs-tabs-wrap">
          <div class="vs-tabs" role="tablist">
            <button type="button" class="vs-tab is-active" data-tab="questions" role="tab" aria-selected="true">
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><path d="M9.09 9a3 3 0 0 1 5.83 1c0 2-3 3-3 3"/><line x1="12" y1="17" x2="12.01" y2="17"/></svg>
              Questions
            </button>
            <button type="button" class="vs-tab" data-tab="responses" role="tab" aria-selected="false">
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>
              Responses
            </button>
            <button type="button" class="vs-tab" data-tab="settings" role="tab" aria-selected="false">
              <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 0 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 0 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 0 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 0 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z"/></svg>
              Settings
            </button>
          </div>
        </div>

        <!-- TAB 1: QUESTIONS -->
        <section id="vs-panel-questions" class="vs-stack">
          <div class="vs-card">
            <div class="vs-card-accent"></div>
            {banner_preview}
            <div class="vs-card-body">
              <input type="text" class="vs-inline-title" id="vs-form-title" value="{html.escape(form['name'])}" placeholder="Untitled form" maxlength="100"{ro_attr}>
              <input type="text" class="vs-inline-sub" id="vs-form-desc" value="{html.escape(form['description'])}" placeholder="Your description goes here..." maxlength="500"{ro_attr}>
              <div class="vs-accept-row{accept_cls}" id="vs-header-accept-status">{accept_txt}</div>
            </div>
          </div>

          <div id="vs-questions-list" style="display:flex;flex-direction:column;gap:14px;"></div>

          {"<div class='vs-add-wrap'><button type='button' class='vs-add-btn' id='vs-add-question-btn' title='Add Question'>+</button></div>" if can_edit else ""}

          <div class="vs-card">
            <div class="vs-card-accent"></div>
            <div class="vs-card-body">
              <div style="font-size:17px;font-weight:650;color:#f4f4f6;margin-bottom:6px;">Submission Message</div>
              <textarea class="vs-inline-sub" id="vs-submission-msg" rows="2" maxlength="1000" placeholder="Your response has been recorded and is under review by application reviewers."{ro_attr}>{html.escape(form['submission_message'])}</textarea>
            </div>
          </div>
        </section>

        <!-- TAB 2: RESPONSES -->
        <section id="vs-panel-responses" class="vs-stack vs-hidden">
          <div class="vs-card">
            <div class="vs-card-accent"></div>
            <div class="vs-card-body">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;">
                <h2 style="margin:0;font-size:20px;color:#f4f4f6;" id="vs-resp-total-title">{len(submissions)} Response{"s" if len(submissions) != 1 else ""}</h2>
                <button type="button" class="vs-icon-btn" id="vs-resp-search-toggle" title="Search applicants">
                  <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>
                </button>
              </div>
              <div id="vs-resp-search-wrap" class="vs-hidden" style="margin-top:10px;">
                <input type="text" class="vs-text-input" id="vs-resp-search" placeholder="Filter by applicant name or Discord ID...">
              </div>
              <div style="margin-top:14px;">
                <label class="vs-switch">
                  <input type="checkbox" id="vs-resp-accepting-toggle"{" checked" if form["enabled"] else ""}{dis_attr}>
                  <span class="vs-switch-track"></span>
                  <span style="font-size:14px;font-weight:550;color:#e4e4e7;">Accepting Responses</span>
                </label>
              </div>
              <div class="vs-resp-filters" id="vs-resp-filters">
                <button type="button" class="vs-resp-pill is-active" data-resp-filter="pending">
                  Pending <span class="vs-count-pill vs-count-pending" id="vs-cnt-pending">{len(pending_subs)}</span>
                </button>
                <button type="button" class="vs-resp-pill" data-resp-filter="accepted">
                  Approved <span class="vs-count-pill vs-count-approved" id="vs-cnt-approved">{len(approved_subs)}</span>
                </button>
                <button type="button" class="vs-resp-pill" data-resp-filter="denied">
                  Denied <span class="vs-count-pill vs-count-denied" id="vs-cnt-denied">{len(denied_subs)}</span>
                </button>
              </div>
            </div>
          </div>
          <div id="vs-responses-list" style="display:flex;flex-direction:column;gap:14px;"></div>
        </section>

        <!-- TAB 3: SETTINGS -->
        <section id="vs-panel-settings" class="vs-stack vs-hidden">
          <button type="button" class="vs-btn-dark" style="width:100%;" data-copy-studio-link="1">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
            Copy Form Link
          </button>

          <div class="vs-settings-card">
            <div>
              <h3>General Settings</h3>
              <p class="vs-settings-sub">Control who can respond and how submissions are handled.</p>
            </div>
            <div class="vs-setting-row">
              <label class="vs-setting-label" for="vs-set-form-type">Form Type</label>
              <select class="vs-select" id="vs-set-form-type"{dis_attr}>{ft_options}</select>
            </div>
            <label class="vs-setting-toggle">
              <span class="vs-switch"><input type="checkbox" id="vs-set-enabled"{" checked" if form["enabled"] else ""}{dis_attr}><span class="vs-switch-track"></span></span>
              <span><div class="vs-setting-label">Accepting Responses</div><div class="vs-setting-help">Allow members to submit new responses to this form.</div></span>
            </label>
            <label class="vs-setting-toggle">
              <span class="vs-switch"><input type="checkbox" id="vs-set-copy-dm"{" checked" if settings.get("send_copy_dm") else ""}{dis_attr}><span class="vs-switch-track"></span></span>
              <span><div class="vs-setting-label">Send responders a copy of their response</div><div class="vs-setting-help">Direct message applicants a copy of their submitted answers.</div></span>
            </label>
            <label class="vs-setting-toggle">
              <span class="vs-switch"><input type="checkbox" id="vs-set-stage"{" checked" if settings.get("stage_responses") else ""}{dis_attr}><span class="vs-switch-track"></span></span>
              <span><div class="vs-setting-label">Stage Responses</div><div class="vs-setting-help">Enable the interview / staging review step before final approval or denial.</div></span>
            </label>
            <div class="vs-setting-row">
              <label class="vs-setting-label" for="vs-set-cooldown">Cooldown (days)</label>
              <div class="vs-setting-help">How many days a user must wait to apply again after being reviewed.</div>
              <input type="number" class="vs-text-input" id="vs-set-cooldown" min="0" max="365" value="{int(settings.get('cooldown_days', 0))}"{dis_attr}>
            </div>
            <label class="vs-setting-toggle">
              <span class="vs-switch"><input type="checkbox" id="vs-set-allow-multi"{" checked" if settings.get("allow_multiple") else ""}{dis_attr}><span class="vs-switch-track"></span></span>
              <span><div class="vs-setting-label">Allow Multiple Submissions</div><div class="vs-setting-help">When enabled, users can submit multiple responses even if they have a pending response awaiting review.</div></span>
            </label>
          </div>

          <div class="vs-settings-card">
            <div>
              <h3>Form Styles</h3>
              <p class="vs-settings-sub">Customize the appearance of this Vector form.</p>
            </div>
            <div class="vs-setting-row">
              <label class="vs-setting-label" for="vs-set-color">Color</label>
              <div class="vs-color-row">
                <input type="color" id="vs-set-color-picker" value="{html.escape(accent)}" style="width:40px;height:36px;border:none;background:transparent;cursor:pointer;"{dis_attr}>
                <input type="text" class="vs-text-input" id="vs-set-color" value="{html.escape(accent)}" style="max-width:140px;" maxlength="7"{dis_attr}>
                {preset_dots}
              </div>
            </div>
            <div class="vs-setting-row">
              <label class="vs-setting-label" for="vs-set-banner">Banner Image URL (Optional)</label>
              <div class="vs-setting-help">Recommended banner size: 800 × 160 px (5:1 ratio, HTTPS image URL).</div>
              <input type="url" class="vs-text-input" id="vs-set-banner" value="{html.escape(str(settings.get('banner_url') or ''))}" placeholder="https://..."{dis_attr}>
            </div>
          </div>

          <div class="vs-settings-card">
            <div>
              <h3>Discord Settings</h3>
              <p class="vs-settings-sub">Configure how this form integrates with {html.escape(guild.name)}.</p>
            </div>
            <label class="vs-setting-toggle">
              <span class="vs-switch"><input type="checkbox" id="vs-set-req-member"{" checked" if settings.get("require_discord_member", True) else ""}{dis_attr}><span class="vs-switch-track"></span></span>
              <span><div class="vs-setting-label">Require Discord Member</div><div class="vs-setting-help">When enabled, applicants must be a member of your Discord server.</div></span>
            </label>
            <div class="vs-setting-row">
              <label class="vs-setting-label" for="vs-set-min-age">Minimum Discord Member Age (days)</label>
              <div class="vs-setting-help">How long must a user be a member of your Discord server to apply, in days?</div>
              <input type="number" class="vs-text-input" id="vs-set-min-age" min="0" max="3650" value="{int(settings.get('min_member_age_days', 0))}"{dis_attr}>
            </div>

            <div class="vs-subhead">Roles</div>
            {role_pickers_html}

            <div class="vs-subhead">Channels</div>
            <div class="vs-setting-row">
              <label class="vs-setting-label" for="vs-set-review-ch">Events / Review Channel</label>
              <div class="vs-setting-help">We'll notify you in this channel about new form responses with interactive review buttons.</div>
              <select class="vs-select" id="vs-set-review-ch"{dis_attr}>{review_ch_options}</select>
            </div>
            <div class="vs-setting-row">
              <label class="vs-setting-label" for="vs-set-results-ch">Results Channel</label>
              <div class="vs-setting-help">We'll post application response results here once finalized.</div>
              <select class="vs-select" id="vs-set-results-ch"{dis_attr}>{results_ch_options}</select>
            </div>

            <div class="vs-subhead">DM Templates</div>
            <div class="vs-setting-row">
              <label class="vs-setting-label" for="vs-set-approved-dm">Application Approved DM</label>
              <div class="vs-setting-help">Customize the message sent to a user when their application is approved. Placeholders: <code>{{user}}</code>, <code>{{form}}</code>, <code>{{server}}</code>, <code>{{note}}</code>.</div>
              <textarea class="vs-textarea" id="vs-set-approved-dm" rows="3" maxlength="1500" placeholder="Congratulations {{user}}! Your {{form}} application for {{server}} has been approved."{dis_attr}>{html.escape(str(settings.get("approved_dm") or ""))}</textarea>
            </div>
            <div class="vs-setting-row">
              <label class="vs-setting-label" for="vs-set-denied-dm">Application Denied DM</label>
              <div class="vs-setting-help">Customize the message sent to a user when their application is denied. Placeholders: <code>{{user}}</code>, <code>{{form}}</code>, <code>{{server}}</code>, <code>{{note}}</code>.</div>
              <textarea class="vs-textarea" id="vs-set-denied-dm" rows="3" maxlength="1500" placeholder="Thank you for applying to {{form}} at {{server}}. Unfortunately your application was denied. Reason: {{note}}"{dis_attr}>{html.escape(str(settings.get("denied_dm") or ""))}</textarea>
            </div>
          </div>

          {danger_zone_html}
        </section>
      </div>
    </div>

    <!-- SHARE MODAL: Manage Application Access -->
    <div class="vs-modal-backdrop" id="vs-share-modal" aria-hidden="true">
      <div class="vs-modal" role="dialog" aria-modal="true" aria-labelledby="vs-share-modal-title">
        <div class="vs-modal-head">
          <h2 id="vs-share-modal-title">Manage Application Access</h2>
          <button type="button" class="vs-modal-close" id="vs-share-close" aria-label="Close">×</button>
        </div>
        <div class="vs-role-picker" id="vs-share-role-picker" style="margin-bottom:14px;">
          <input type="text" class="vs-text-input" id="vs-share-role-search" style="border-radius:999px;padding:10px 15px;" placeholder="Add Discord roles..."{dis_attr}>
          <div class="vs-role-menu" id="vs-share-role-menu">{share_role_opts}</div>
        </div>
        <div id="vs-shared-list" style="display:flex;flex-direction:column;gap:8px;min-height:110px;margin-bottom:16px;"></div>

        <div style="border-top:1px solid rgba(255,255,255,0.08);padding-top:14px;">
          <div style="display:flex;align-items:center;gap:8px;font-size:15px;font-weight:650;color:#f4f4f6;margin-bottom:10px;">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="10"/><line x1="2" y1="12" x2="22" y2="12"/><path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/></svg>
            General Access
          </div>
          <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
            <select class="vs-select" id="vs-share-general" style="flex:1;min-width:170px;border-radius:999px;"{dis_attr}>
              <option value="restricted"{" selected" if general_access == "restricted" else ""}>Restricted</option>
              <option value="staff"{" selected" if general_access == "staff" else ""}>Staff Only</option>
              <option value="anyone_with_link"{" selected" if general_access == "anyone_with_link" else ""}>Anyone with the link</option>
            </select>
            <select class="vs-select" id="vs-share-general-role" style="width:138px;border-radius:999px;border-color:rgba(16,185,129,0.55);"{dis_attr}>
              <option value="reviewer"{" selected" if general_role == "reviewer" else ""}>Reviewer</option>
              <option value="editor"{" selected" if general_role == "editor" else ""}>Editor</option>
            </select>
          </div>
          <div style="display:flex;align-items:center;gap:8px;margin-top:12px;font-size:12.5px;color:#8b8f99;">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>
            Administrators of this server have editor access to this application.
          </div>
        </div>

        <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:18px;">
          <button type="button" class="vs-btn-dark" data-copy-studio-link="1">Copy Link</button>
          <button type="button" class="vs-btn-emerald" id="vs-share-save-btn"{dis_attr}>Save</button>
        </div>
      </div>
    </div>

    <div class="vs-toast" id="vs-toast"></div>
    <script>
    (function() {{
      const STATE = {_safe_json_for_script(studio_state)};
      const FORM = STATE.form;
      const CAN_EDIT = !!STATE.canEdit;
      const CAN_REVIEW = !!STATE.canReview;
      const ROLES_BY_ID = Object.fromEntries((STATE.roles || []).map(r => [String(r.id), r]));
      const Q_TYPES = [
        {{ key: "short_text", label: "Short Text", icon: "I" }},
        {{ key: "paragraph", label: "Paragraph", icon: "≡" }},
        {{ key: "number", label: "Number", icon: "123" }},
        {{ key: "multiple_choice", label: "Multiple Choice", icon: "◉" }},
        {{ key: "checkbox", label: "Checkbox", icon: "☑" }},
        {{ key: "dropdown", label: "Dropdown", icon: "▾" }},
        {{ key: "linear_scale", label: "Linear Scale", icon: "⋯" }},
        {{ key: "date", label: "Date", icon: "📅" }},
        {{ key: "time", label: "Time", icon: "🕒" }},
      ];
      const Q_TYPE_MAP = Object.fromEntries(Q_TYPES.map(t => [t.key, t]));

      let activeTab = "questions";
      let respFilter = "pending";
      let respSearch = "";
      let saveTimer = null;
      let dragIndex = null;

      const rootEl = document.getElementById("vs-studio-root");
      const saveBadge = document.getElementById("vs-save-badge");
      const crumbName = document.getElementById("vs-crumb-name");
      const toastEl = document.getElementById("vs-toast");

      function esc(str) {{
        return String(str == null ? "" : str)
          .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
          .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
      }}
      function showToast(msg) {{
        if (!toastEl) return;
        toastEl.textContent = msg;
        toastEl.classList.add("is-show");
        setTimeout(() => toastEl.classList.remove("is-show"), 2300);
      }}
      function setSaveStatus(state, text) {{
        if (!saveBadge) return;
        saveBadge.classList.remove("is-saving", "is-error");
        if (state === "saving") saveBadge.classList.add("is-saving");
        if (state === "error") saveBadge.classList.add("is-error");
        saveBadge.textContent = text;
      }}

      async function saveNow() {{
        if (!CAN_EDIT) return true;
        if (saveTimer) {{ clearTimeout(saveTimer); saveTimer = null; }}
        setSaveStatus("saving", "Saving...");
        try {{
          const res = await fetch(`/api/dashboard/${{STATE.guildId}}/applications/forms/${{STATE.formId}}`, {{
            method: "PUT",
            headers: {{ "Content-Type": "application/json", "X-CSRF-Token": STATE.csrf }},
            body: JSON.stringify({{
              csrf_token: STATE.csrf,
              name: FORM.name,
              description: FORM.description,
              form_type: FORM.form_type,
              enabled: FORM.enabled,
              submission_message: FORM.submission_message,
              review_channel_id: FORM.review_channel_id || null,
              questions: FORM.questions,
              settings: FORM.settings,
            }})
          }});
          if (!res.ok) {{
            setSaveStatus("error", "Save failed");
            return false;
          }}
          const data = await res.json();
          if (data.form) {{
            FORM.name = data.form.name;
            FORM.settings = data.form.settings;
            if (crumbName) crumbName.textContent = FORM.name;
          }}
          setSaveStatus("saved", "✓ Up to date");
          return true;
        }} catch {{
          setSaveStatus("error", "Save failed");
          return false;
        }}
      }}
      function scheduleSave() {{
        if (!CAN_EDIT) return;
        setSaveStatus("saving", "Saving...");
        if (saveTimer) clearTimeout(saveTimer);
        saveTimer = setTimeout(saveNow, 500);
      }}

      function syncAcceptingUI() {{
        const headerStatus = document.getElementById("vs-header-accept-status");
        if (headerStatus) {{
          headerStatus.textContent = FORM.enabled ? "✓ Accepting Responses" : "✕ Not Accepting Responses";
          headerStatus.classList.toggle("is-closed", !FORM.enabled);
        }}
        const t1 = document.getElementById("vs-resp-accepting-toggle");
        const t2 = document.getElementById("vs-set-enabled");
        if (t1) t1.checked = !!FORM.enabled;
        if (t2) t2.checked = !!FORM.enabled;
      }}

      // Tab Switching
      function switchTab(tab) {{
        activeTab = tab;
        document.querySelectorAll(".vs-tab").forEach(btn => {{
          const on = btn.getAttribute("data-tab") === tab;
          btn.classList.toggle("is-active", on);
          btn.setAttribute("aria-selected", on ? "true" : "false");
        }});
        ["questions", "responses", "settings"].forEach(p => {{
          const el = document.getElementById("vs-panel-" + p);
          if (el) el.classList.toggle("vs-hidden", p !== tab);
        }});
        if (tab === "responses") renderResponses();
      }}
      document.querySelectorAll(".vs-tab").forEach(btn => {{
        btn.addEventListener("click", () => switchTab(btn.getAttribute("data-tab") || "questions"));
      }});
      if (window.location.hash === "#responses") switchTab("responses");
      if (window.location.hash === "#settings") switchTab("settings");

      // Copy Link Buttons
      document.querySelectorAll("[data-copy-studio-link]").forEach(btn => {{
        btn.addEventListener("click", async () => {{
          try {{ await navigator.clipboard.writeText(STATE.publicUrl); showToast("Form link copied!"); }}
          catch {{ showToast(STATE.publicUrl); }}
        }});
      }});

      // Header Inputs
      const titleInput = document.getElementById("vs-form-title");
      const descInput = document.getElementById("vs-form-desc");
      const subMsgInput = document.getElementById("vs-submission-msg");
      if (titleInput) titleInput.addEventListener("input", () => {{
        FORM.name = titleInput.value.trim() || "Untitled form";
        if (crumbName) crumbName.textContent = FORM.name;
        scheduleSave();
      }});
      if (descInput) descInput.addEventListener("input", () => {{
        FORM.description = descInput.value;
        scheduleSave();
      }});
      if (subMsgInput) subMsgInput.addEventListener("input", () => {{
        FORM.submission_message = subMsgInput.value;
        scheduleSave();
      }});

      // Questions Builder
      const qListEl = document.getElementById("vs-questions-list");
      function renderQuestionPreview(q, idx) {{
        const dis = CAN_EDIT ? "" : " disabled";
        if (q.type === "short_text") return '<div class="vs-q-ghost-input">Short answer text</div>';
        if (q.type === "paragraph") return '<div class="vs-q-ghost-input" style="min-height:58px;">Long answer text</div>';
        if (q.type === "number") return '<div class="vs-q-ghost-input">Numeric answer (0-9)</div>';
        if (q.type === "date") return '<div class="vs-q-ghost-input">Date picker (YYYY-MM-DD)</div>';
        if (q.type === "time") return '<div class="vs-q-ghost-input">Time picker (HH:MM)</div>';
        if (q.type === "multiple_choice" || q.type === "checkbox" || q.type === "dropdown") {{
          const opts = Array.isArray(q.options) && q.options.length ? q.options : ["Option 1"];
          q.options = opts;
          const marker = q.type === "multiple_choice" ? "○" : (q.type === "checkbox" ? "☐" : null);
          const rows = opts.map((opt, oi) => `
            <div class="vs-opt-row">
              <span class="vs-opt-marker">${{marker || (oi + 1) + "."}}</span>
              <input type="text" class="vs-opt-input" data-opt-q="${{idx}}" data-opt-i="${{oi}}" value="${{esc(opt)}}" placeholder="Option ${{oi + 1}}"${{dis}}>
              ${{CAN_EDIT && opts.length > 1 ? `<button type="button" class="vs-opt-del" data-del-opt-q="${{idx}}" data-del-opt-i="${{oi}}">×</button>` : ""}}
            </div>
          `).join("");
          const addBtn = CAN_EDIT ? `<button type="button" class="vs-add-opt-btn" data-add-opt-q="${{idx}}">+ Add option</button>` : "";
          return `<div class="vs-opt-list">${{rows}}${{addBtn}}</div>`;
        }}
        if (q.type === "linear_scale") {{
          const sMin = Number(q.scale_min ?? 1);
          const sMax = Number(q.scale_max ?? 5);
          const maxOpts = [2,3,4,5,6,7,8,9,10].map(n => `<option value="${{n}}"${{n === sMax ? " selected" : ""}}>${{n}}</option>`).join("");
          return `
            <div class="vs-scale-cfg">
              <select data-scale-min="${{idx}}"${{dis}}>
                <option value="0"${{sMin === 0 ? " selected" : ""}}>0</option>
                <option value="1"${{sMin === 1 ? " selected" : ""}}>1</option>
              </select>
              <span class="muted">to</span>
              <select data-scale-max="${{idx}}"${{dis}}>${{maxOpts}}</select>
              <input type="text" data-scale-min-lbl="${{idx}}" value="${{esc(q.scale_min_label || "")}}" placeholder="Min label (optional)"${{dis}}>
              <input type="text" data-scale-max-lbl="${{idx}}" value="${{esc(q.scale_max_label || "")}}" placeholder="Max label (optional)"${{dis}}>
            </div>
          `;
        }}
        return "";
      }}

      function renderQuestions() {{
        if (!qListEl) return;
        const ro = CAN_EDIT ? "" : " readonly";
        qListEl.innerHTML = FORM.questions.map((q, idx) => {{
          const tMeta = Q_TYPE_MAP[q.type] || Q_TYPES[0];
          const menuItems = Q_TYPES.map(t => `
            <button type="button" class="vs-type-opt${{t.key === q.type ? " is-selected" : ""}}" data-set-qtype="${{idx}}" data-type-key="${{t.key}}">
              <span class="vs-type-opt-l"><span style="width:22px;text-align:center;font-size:12px;opacity:.85;">${{esc(t.icon)}}</span>${{esc(t.label)}}</span>
              <span>${{t.key === q.type ? "✓" : ""}}</span>
            </button>
          `).join("");
          return `
          <div class="vs-q-card" data-q-idx="${{idx}}" draggable="${{CAN_EDIT ? "true" : "false"}}">
            <div class="vs-drag-handle" title="Drag to reorder">⋮⋮</div>
            <input type="text" class="vs-q-title" data-q-title="${{idx}}" value="${{esc(q.title)}}" placeholder="Question title goes here..." maxlength="250"${{ro}}>
            <input type="text" class="vs-q-desc" data-q-desc="${{idx}}" value="${{esc(q.description || "")}}" placeholder="Question description goes here..." maxlength="500"${{ro}}>
            <div class="vs-q-preview">${{renderQuestionPreview(q, idx)}}</div>
            <div class="vs-q-footer">
              <div class="vs-q-actions">
                ${{CAN_EDIT ? `
                  <button type="button" class="vs-icon-btn is-danger" data-q-del="${{idx}}" title="Delete question">
                    <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6M14 11v6"/></svg>
                  </button>
                  <button type="button" class="vs-icon-btn" data-q-dup="${{idx}}" title="Duplicate question">
                    <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>
                  </button>
                  <button type="button" class="vs-icon-btn" data-q-up="${{idx}}" title="Move up" ${{idx === 0 ? "disabled" : ""}}>↑</button>
                  <button type="button" class="vs-icon-btn" data-q-down="${{idx}}" title="Move down" ${{idx === FORM.questions.length - 1 ? "disabled" : ""}}>↓</button>
                  <span class="vs-divider-v"></span>
                ` : ""}}
                <button type="button" class="vs-req-btn${{q.required ? " is-on" : ""}}" data-q-req="${{idx}}" ${{CAN_EDIT ? "" : "disabled"}}>
                  <span class="vs-req-dot">${{q.required ? "✓" : ""}}</span>
                  Required
                </button>
              </div>
              <div class="vs-type-dd" data-type-dd="${{idx}}">
                <button type="button" class="vs-type-trigger" data-type-toggle="${{idx}}" ${{CAN_EDIT ? "" : "disabled"}}>
                  <span style="display:inline-flex;align-items:center;gap:8px;"><span style="opacity:.8;font-size:12px;">${{esc(tMeta.icon)}}</span>${{esc(tMeta.label)}}</span>
                  <span style="opacity:.65;">↕</span>
                </button>
                <div class="vs-type-menu">${{menuItems}}</div>
              </div>
            </div>
          </div>`;
        }}).join("");
        bindQuestionEvents();
      }}

      function bindQuestionEvents() {{
        if (!qListEl) return;
        qListEl.querySelectorAll("[data-q-title]").forEach(el => {{
          el.addEventListener("input", () => {{
            FORM.questions[Number(el.getAttribute("data-q-title"))].title = el.value;
            scheduleSave();
          }});
        }});
        qListEl.querySelectorAll("[data-q-desc]").forEach(el => {{
          el.addEventListener("input", () => {{
            FORM.questions[Number(el.getAttribute("data-q-desc"))].description = el.value;
            scheduleSave();
          }});
        }});
        qListEl.querySelectorAll("[data-q-del]").forEach(el => {{
          el.addEventListener("click", () => {{
            FORM.questions.splice(Number(el.getAttribute("data-q-del")), 1);
            renderQuestions(); scheduleSave();
          }});
        }});
        qListEl.querySelectorAll("[data-q-dup]").forEach(el => {{
          el.addEventListener("click", () => {{
            const i = Number(el.getAttribute("data-q-dup"));
            if (FORM.questions.length >= 20) {{ showToast("Maximum 20 questions per form."); return; }}
            const clone = JSON.parse(JSON.stringify(FORM.questions[i]));
            clone.id = "q_" + Date.now();
            FORM.questions.splice(i + 1, 0, clone);
            renderQuestions(); scheduleSave();
          }});
        }});
        qListEl.querySelectorAll("[data-q-up]").forEach(el => {{
          el.addEventListener("click", () => {{
            const i = Number(el.getAttribute("data-q-up"));
            if (i <= 0) return;
            [FORM.questions[i - 1], FORM.questions[i]] = [FORM.questions[i], FORM.questions[i - 1]];
            renderQuestions(); scheduleSave();
          }});
        }});
        qListEl.querySelectorAll("[data-q-down]").forEach(el => {{
          el.addEventListener("click", () => {{
            const i = Number(el.getAttribute("data-q-down"));
            if (i >= FORM.questions.length - 1) return;
            [FORM.questions[i + 1], FORM.questions[i]] = [FORM.questions[i], FORM.questions[i + 1]];
            renderQuestions(); scheduleSave();
          }});
        }});
        qListEl.querySelectorAll("[data-q-req]").forEach(el => {{
          el.addEventListener("click", () => {{
            const i = Number(el.getAttribute("data-q-req"));
            FORM.questions[i].required = !FORM.questions[i].required;
            renderQuestions(); scheduleSave();
          }});
        }});
        qListEl.querySelectorAll("[data-type-toggle]").forEach(el => {{
          el.addEventListener("click", (e) => {{
            e.stopPropagation();
            const dd = el.closest(".vs-type-dd");
            const wasOpen = dd?.classList.contains("is-open");
            document.querySelectorAll(".vs-type-dd.is-open").forEach(x => x.classList.remove("is-open"));
            if (dd && !wasOpen) dd.classList.add("is-open");
          }});
        }});
        qListEl.querySelectorAll("[data-set-qtype]").forEach(el => {{
          el.addEventListener("click", () => {{
            const i = Number(el.getAttribute("data-set-qtype"));
            const tKey = el.getAttribute("data-type-key") || "short_text";
            FORM.questions[i].type = tKey;
            if (["multiple_choice", "checkbox", "dropdown"].includes(tKey) && (!FORM.questions[i].options || !FORM.questions[i].options.length)) {{
              FORM.questions[i].options = ["Option 1", "Option 2"];
            }}
            renderQuestions(); scheduleSave();
          }});
        }});
        qListEl.querySelectorAll("[data-opt-q]").forEach(el => {{
          el.addEventListener("input", () => {{
            const qi = Number(el.getAttribute("data-opt-q"));
            const oi = Number(el.getAttribute("data-opt-i"));
            FORM.questions[qi].options[oi] = el.value;
            scheduleSave();
          }});
        }});
        qListEl.querySelectorAll("[data-add-opt-q]").forEach(el => {{
          el.addEventListener("click", () => {{
            const qi = Number(el.getAttribute("data-add-opt-q"));
            FORM.questions[qi].options.push("Option " + (FORM.questions[qi].options.length + 1));
            renderQuestions(); scheduleSave();
          }});
        }});
        qListEl.querySelectorAll("[data-del-opt-q]").forEach(el => {{
          el.addEventListener("click", () => {{
            const qi = Number(el.getAttribute("data-del-opt-q"));
            const oi = Number(el.getAttribute("data-del-opt-i"));
            FORM.questions[qi].options.splice(oi, 1);
            renderQuestions(); scheduleSave();
          }});
        }});
        qListEl.querySelectorAll("[data-scale-min]").forEach(el => {{
          el.addEventListener("change", () => {{
            FORM.questions[Number(el.getAttribute("data-scale-min"))].scale_min = Number(el.value);
            scheduleSave();
          }});
        }});
        qListEl.querySelectorAll("[data-scale-max]").forEach(el => {{
          el.addEventListener("change", () => {{
            FORM.questions[Number(el.getAttribute("data-scale-max"))].scale_max = Number(el.value);
            scheduleSave();
          }});
        }});
        qListEl.querySelectorAll("[data-scale-min-lbl]").forEach(el => {{
          el.addEventListener("input", () => {{
            FORM.questions[Number(el.getAttribute("data-scale-min-lbl"))].scale_min_label = el.value;
            scheduleSave();
          }});
        }});
        qListEl.querySelectorAll("[data-scale-max-lbl]").forEach(el => {{
          el.addEventListener("input", () => {{
            FORM.questions[Number(el.getAttribute("data-scale-max-lbl"))].scale_max_label = el.value;
            scheduleSave();
          }});
        }});
        if (CAN_EDIT) {{
          qListEl.querySelectorAll(".vs-q-card").forEach(card => {{
            card.addEventListener("dragstart", () => {{
              dragIndex = Number(card.getAttribute("data-q-idx"));
              card.classList.add("is-dragging");
            }});
            card.addEventListener("dragend", () => {{
              card.classList.remove("is-dragging");
              qListEl.querySelectorAll(".is-drag-over").forEach(c => c.classList.remove("is-drag-over"));
            }});
            card.addEventListener("dragover", (e) => {{
              e.preventDefault();
              card.classList.add("is-drag-over");
            }});
            card.addEventListener("dragleave", () => card.classList.remove("is-drag-over"));
            card.addEventListener("drop", (e) => {{
              e.preventDefault();
              card.classList.remove("is-drag-over");
              const targetIdx = Number(card.getAttribute("data-q-idx"));
              if (dragIndex === null || dragIndex === targetIdx) return;
              const [moved] = FORM.questions.splice(dragIndex, 1);
              FORM.questions.splice(targetIdx, 0, moved);
              dragIndex = null;
              renderQuestions(); scheduleSave();
            }});
          }});
        }}
      }}

      const addQBtn = document.getElementById("vs-add-question-btn");
      if (addQBtn) {{
        addQBtn.addEventListener("click", () => {{
          if (FORM.questions.length >= 20) {{ showToast("Maximum 20 questions per form."); return; }}
          FORM.questions.push({{
            id: "q_" + Date.now(),
            title: "Question " + (FORM.questions.length + 1),
            description: "",
            type: "short_text",
            required: true,
            options: [],
            scale_min: 1,
            scale_max: 5,
            scale_min_label: "",
            scale_max_label: "",
          }});
          renderQuestions();
          scheduleSave();
        }});
      }}

      // Responses Tab
      const respListEl = document.getElementById("vs-responses-list");
      const respSearchToggle = document.getElementById("vs-resp-search-toggle");
      const respSearchWrap = document.getElementById("vs-resp-search-wrap");
      const respSearchInput = document.getElementById("vs-resp-search");
      if (respSearchToggle && respSearchWrap) {{
        respSearchToggle.addEventListener("click", () => {{
          respSearchWrap.classList.toggle("vs-hidden");
          if (!respSearchWrap.classList.contains("vs-hidden") && respSearchInput) respSearchInput.focus();
        }});
      }}
      if (respSearchInput) {{
        respSearchInput.addEventListener("input", () => {{
          respSearch = respSearchInput.value.trim().toLowerCase();
          renderResponses();
        }});
      }}
      document.querySelectorAll("[data-resp-filter]").forEach(btn => {{
        btn.addEventListener("click", () => {{
          respFilter = btn.getAttribute("data-resp-filter") || "pending";
          document.querySelectorAll("[data-resp-filter]").forEach(b => b.classList.toggle("is-active", b === btn));
          renderResponses();
        }});
      }});
      const respAcceptToggle = document.getElementById("vs-resp-accepting-toggle");
      if (respAcceptToggle) {{
        respAcceptToggle.addEventListener("change", () => {{
          FORM.enabled = !!respAcceptToggle.checked;
          syncAcceptingUI();
          saveNow();
        }});
      }}

      function updateResponseCounts() {{
        const pendingCnt = STATE.submissions.filter(s => s.status === "pending" || s.status === "interview").length;
        const appCnt = STATE.submissions.filter(s => s.status === "accepted").length;
        const denCnt = STATE.submissions.filter(s => s.status === "denied").length;
        const elP = document.getElementById("vs-cnt-pending");
        const elA = document.getElementById("vs-cnt-approved");
        const elD = document.getElementById("vs-cnt-denied");
        const elT = document.getElementById("vs-resp-total-title");
        if (elP) elP.textContent = String(pendingCnt);
        if (elA) elA.textContent = String(appCnt);
        if (elD) elD.textContent = String(denCnt);
        if (elT) elT.textContent = `${{STATE.submissions.length}} Response${{STATE.submissions.length === 1 ? "" : "s"}}`;
      }}

      function renderResponses() {{
        if (!respListEl) return;
        updateResponseCounts();
        const filtered = STATE.submissions.filter(s => {{
          const matchStatus = respFilter === "pending"
            ? (s.status === "pending" || s.status === "interview")
            : (s.status === respFilter);
          if (!matchStatus) return false;
          if (!respSearch) return true;
          return s.username.toLowerCase().includes(respSearch) || String(s.user_id).includes(respSearch);
        }});
        if (!filtered.length) {{
          const label = respFilter === "pending" ? "Pending" : (respFilter === "accepted" ? "Approved" : "Denied");
          respListEl.innerHTML = `
            <div class="vs-empty-box">
              <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" style="color:#71717a;"><polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/></svg>
              <h3>No responses yet</h3>
              <p>${{label}} responses will appear here once they are submitted.</p>
              <button type="button" class="vs-btn-dark" id="vs-empty-copy-btn">Copy Form Link</button>
            </div>`;
          const cbtn = document.getElementById("vs-empty-copy-btn");
          if (cbtn) cbtn.addEventListener("click", async () => {{
            try {{ await navigator.clipboard.writeText(STATE.publicUrl); showToast("Form link copied!"); }}
            catch {{ showToast(STATE.publicUrl); }}
          }});
          return;
        }}
        respListEl.innerHTML = filtered.map(s => {{
          const statusLabel = s.status === "accepted" ? "Approved" : (s.status === "denied" ? "Denied" : (s.status === "interview" ? "Interview Stage" : "Pending"));
          const pillStyle = s.status === "accepted"
            ? "background:rgba(16,185,129,0.16);color:#34d399;"
            : (s.status === "denied"
              ? "background:rgba(239,68,68,0.16);color:#f87171;"
              : "background:rgba(245,158,11,0.16);color:#fbbf24;");
          const qaHtml = (s.answers || []).map(([q, a]) => `
            <div class="vs-qa-item">
              <div class="vs-qa-q">${{esc(q)}}</div>
              <div class="vs-qa-a">${{esc(a || "No response provided.")}}</div>
            </div>
          `).join("");
          const canAct = CAN_REVIEW && FORM.form_type !== "form" && (s.status === "pending" || s.status === "interview");
          const stageBtn = (FORM.settings.stage_responses && s.status !== "interview")
            ? `<button type="button" class="vs-btn-amber" data-decide-sub="${{s.id}}" data-decide-act="interview">Interview</button>`
            : "";
          const actionBar = canAct ? `
            <div class="vs-review-bar">
              <input type="text" class="vs-review-note" id="vs-note-${{s.id}}" placeholder="Optional review note or feedback..." maxlength="500">
              <button type="button" class="vs-btn-emerald" style="padding:8px 14px;" data-decide-sub="${{s.id}}" data-decide-act="accept">Approve</button>
              ${{stageBtn}}
              <button type="button" class="vs-btn-danger" data-decide-sub="${{s.id}}" data-decide-act="deny">Deny</button>
            </div>
          ` : (s.review_note ? `<div class="muted" style="font-size:12.5px;margin-top:12px;">Review Note: ${{esc(s.review_note)}}</div>` : "");
          const fmtLocalTs = (ts, fallback) => {{
            if (ts && Number.isFinite(Number(ts)) && Number(ts) > 0) {{
              if (window.vectorFormatLocalTime) return window.vectorFormatLocalTime(ts, "datetime");
              return new Date(Number(ts) * 1000).toLocaleString(undefined, {{
                year: "numeric", month: "short", day: "numeric", hour: "numeric", minute: "2-digit", timeZoneName: "short"
              }});
            }}
            return fallback || "";
          }};
          const submittedTxt = fmtLocalTs(s.created_at_ts, s.created_at);
          const reviewedSuffix = (s.reviewed_at_ts || s.reviewed_at) ? ` · Reviewed ${{esc(fmtLocalTs(s.reviewed_at_ts, s.reviewed_at))}}` : "";
          return `
            <div class="vs-resp-card" data-sub-card="${{s.id}}">
              <div class="vs-resp-head">
                <div>
                  <div style="font-size:15.5px;font-weight:700;color:#f4f4f6;">${{esc(s.username)}} <span class="muted" style="font-weight:500;font-size:12.5px;">#${{s.id}} • ${{esc(s.user_id)}}</span></div>
                  <div class="muted" style="font-size:12px;margin-top:3px;">Submitted ${{esc(submittedTxt)}}${{reviewedSuffix}}</div>
                </div>
                <span class="pill" style="${{pillStyle}}">${{statusLabel}}</span>
              </div>
              <div class="vs-qa-list">${{qaHtml}}</div>
              ${{actionBar}}
            </div>
          `;
        }}).join("");

        respListEl.querySelectorAll("[data-decide-sub]").forEach(btn => {{
          btn.addEventListener("click", async () => {{
            const subId = Number(btn.getAttribute("data-decide-sub"));
            const action = btn.getAttribute("data-decide-act");
            const noteEl = document.getElementById("vs-note-" + subId);
            const note = noteEl ? noteEl.value.trim() : "";
            btn.disabled = true;
            const res = await fetch(`/api/dashboard/${{STATE.guildId}}/applications/submissions/${{subId}}/decide`, {{
              method: "POST",
              headers: {{ "Content-Type": "application/json", "X-CSRF-Token": STATE.csrf }},
              body: JSON.stringify({{ action, note, csrf_token: STATE.csrf }})
            }});
            const data = await res.json().catch(() => ({{}}));
            if (res.ok && data.ok) {{
              const item = STATE.submissions.find(x => x.id === subId);
              if (item && data.submission) {{
                item.status = data.submission.status;
                item.review_note = data.submission.review_note || "";
              }}
              showToast(`Application #${{subId}} updated!`);
              renderResponses();
            }} else {{
              btn.disabled = false;
              showToast(data.error || "Could not update submission.");
            }}
          }});
        }});
      }}

      // Settings Bindings
      function bindSetting(id, evt, handler) {{
        const el = document.getElementById(id);
        if (el) el.addEventListener(evt, () => {{ handler(el); scheduleSave(); }});
      }}
      bindSetting("vs-set-form-type", "change", el => {{ FORM.form_type = el.value; }});
      bindSetting("vs-set-enabled", "change", el => {{ FORM.enabled = !!el.checked; syncAcceptingUI(); }});
      bindSetting("vs-set-copy-dm", "change", el => {{ FORM.settings.send_copy_dm = !!el.checked; }});
      bindSetting("vs-set-stage", "change", el => {{ FORM.settings.stage_responses = !!el.checked; }});
      bindSetting("vs-set-cooldown", "change", el => {{ FORM.settings.cooldown_days = Math.max(0, Number(el.value || 0)); }});
      bindSetting("vs-set-allow-multi", "change", el => {{ FORM.settings.allow_multiple = !!el.checked; }});
      bindSetting("vs-set-req-member", "change", el => {{ FORM.settings.require_discord_member = !!el.checked; }});
      bindSetting("vs-set-min-age", "change", el => {{ FORM.settings.min_member_age_days = Math.max(0, Number(el.value || 0)); }});
      bindSetting("vs-set-review-ch", "change", el => {{ FORM.review_channel_id = el.value || ""; }});
      bindSetting("vs-set-results-ch", "change", el => {{ FORM.settings.results_channel_id = el.value || null; }});
      bindSetting("vs-set-approved-dm", "input", el => {{ FORM.settings.approved_dm = el.value; }});
      bindSetting("vs-set-denied-dm", "input", el => {{ FORM.settings.denied_dm = el.value; }});
      bindSetting("vs-set-banner", "input", el => {{
        FORM.settings.banner_url = el.value.trim();
        const img = document.getElementById("vs-header-banner");
        if (img) {{
          if (/^https?:\\/\\//i.test(FORM.settings.banner_url)) {{
            img.src = FORM.settings.banner_url;
            img.classList.remove("vs-hidden");
          }} else {{
            img.classList.add("vs-hidden");
          }}
        }}
      }});

      function applyAccentColor(hex) {{
        if (!/^#[0-9a-fA-F]{{6}}$/.test(hex)) return;
        FORM.settings.accent_color = hex.toLowerCase();
        if (rootEl) rootEl.style.setProperty("--vs-accent", FORM.settings.accent_color);
        const cp = document.getElementById("vs-set-color-picker");
        const ct = document.getElementById("vs-set-color");
        if (cp) cp.value = FORM.settings.accent_color;
        if (ct) ct.value = FORM.settings.accent_color;
        document.querySelectorAll("[data-color-preset]").forEach(d => {{
          d.classList.toggle("is-active", d.getAttribute("data-color-preset") === FORM.settings.accent_color);
        }});
        scheduleSave();
      }}
      const cpEl = document.getElementById("vs-set-color-picker");
      const ctEl = document.getElementById("vs-set-color");
      if (cpEl) cpEl.addEventListener("input", () => applyAccentColor(cpEl.value));
      if (ctEl) ctEl.addEventListener("input", () => applyAccentColor(ctEl.value.trim()));
      document.querySelectorAll("[data-color-preset]").forEach(d => {{
        d.addEventListener("click", () => applyAccentColor(d.getAttribute("data-color-preset") || "#10b981"));
      }});

      // Multi-select Role Chip Pickers
      document.querySelectorAll("[data-role-picker]").forEach(picker => {{
        const key = picker.getAttribute("data-role-picker");
        const box = picker.querySelector(".vs-role-box");
        const search = picker.querySelector(".vs-role-search");
        const menu = picker.querySelector(".vs-role-menu");

        function syncPicker() {{
          const list = Array.isArray(FORM.settings[key]) ? FORM.settings[key] : [];
          FORM.settings[key] = list;
          const set = new Set(list.map(String));
          if (box) {{
            box.querySelectorAll(".vs-role-chip").forEach(c => c.remove());
            list.forEach(rid => {{
              const r = ROLES_BY_ID[String(rid)];
              const chip = document.createElement("span");
              chip.className = "vs-role-chip";
              chip.setAttribute("data-chip-id", String(rid));
              chip.innerHTML = `<span class="vs-role-dot" style="background:${{esc(r ? r.color : "#99aab5")}};"></span>@${{esc(r ? r.name : ("role-" + rid))}}${{CAN_EDIT ? `<button type="button" data-remove-role="${{esc(rid)}}">×</button>` : ""}}`;
              if (search) box.insertBefore(chip, search); else box.appendChild(chip);
            }});
            box.querySelectorAll("[data-remove-role]").forEach(btn => {{
              btn.addEventListener("click", (e) => {{
                e.stopPropagation();
                const rid = btn.getAttribute("data-remove-role");
                FORM.settings[key] = FORM.settings[key].filter(x => String(x) !== String(rid));
                syncPicker(); scheduleSave();
              }});
            }});
          }}
          if (menu) {{
            menu.querySelectorAll("[data-role-id]").forEach(opt => {{
              const on = set.has(String(opt.getAttribute("data-role-id")));
              opt.classList.toggle("is-selected", on);
              const chk = opt.querySelector(".vs-role-chk");
              if (chk) chk.textContent = on ? "✓" : "";
            }});
          }}
        }}

        if (box && CAN_EDIT) {{
          box.addEventListener("click", (e) => {{
            e.stopPropagation();
            document.querySelectorAll(".vs-role-picker.is-open").forEach(p => {{ if (p !== picker) p.classList.remove("is-open"); }});
            picker.classList.add("is-open");
            if (search) search.focus();
          }});
        }}
        if (search && menu) {{
          search.addEventListener("input", () => {{
            const q = search.value.trim().toLowerCase();
            menu.querySelectorAll("[data-role-id]").forEach(opt => {{
              const nm = opt.getAttribute("data-role-name") || "";
              opt.style.display = (!q || nm.includes(q)) ? "" : "none";
            }});
          }});
        }}
        if (menu && CAN_EDIT) {{
          menu.querySelectorAll("[data-role-id]").forEach(opt => {{
            opt.addEventListener("click", (e) => {{
              e.stopPropagation();
              const rid = String(opt.getAttribute("data-role-id"));
              const cur = Array.isArray(FORM.settings[key]) ? FORM.settings[key].map(String) : [];
              if (cur.includes(rid)) {{
                FORM.settings[key] = cur.filter(x => x !== rid);
              }} else {{
                cur.push(rid);
                FORM.settings[key] = cur;
              }}
              syncPicker(); scheduleSave();
            }});
          }});
        }}
        syncPicker();
      }});

      // Delete Form
      const delBtn = document.getElementById("vs-delete-form-btn");
      if (delBtn) {{
        delBtn.addEventListener("click", async () => {{
          if (!confirm(`Delete "${{FORM.name}}"? This cannot be undone.`)) return;
          const res = await fetch(`/api/dashboard/${{STATE.guildId}}/applications/forms/${{STATE.formId}}`, {{
            method: "DELETE",
            headers: {{ "X-CSRF-Token": STATE.csrf }}
          }});
          if (res.ok) {{
            window.location.href = `/dashboard/${{STATE.guildId}}/applications`;
          }} else {{
            showToast("Failed to delete form.");
          }}
        }});
      }}

      // Share Modal (Manage Application Access)
      const shareModal = document.getElementById("vs-share-modal");
      const openShareBtn = document.getElementById("vs-open-share-btn");
      const closeShareBtn = document.getElementById("vs-share-close");
      const sharePicker = document.getElementById("vs-share-role-picker");
      const shareSearch = document.getElementById("vs-share-role-search");
      const shareMenu = document.getElementById("vs-share-role-menu");
      const sharedListEl = document.getElementById("vs-shared-list");
      const shareGeneral = document.getElementById("vs-share-general");
      const shareGeneralRole = document.getElementById("vs-share-general-role");
      const shareSaveBtn = document.getElementById("vs-share-save-btn");

      function ensureAccessObj() {{
        if (!FORM.settings.access || typeof FORM.settings.access !== "object") {{
          FORM.settings.access = {{ general: "staff", general_role: "reviewer", shared_roles: [] }};
        }}
        if (!Array.isArray(FORM.settings.access.shared_roles)) FORM.settings.access.shared_roles = [];
        return FORM.settings.access;
      }}

      function renderSharedRoles() {{
        if (!sharedListEl) return;
        const acc = ensureAccessObj();
        if (!acc.shared_roles.length) {{
          sharedListEl.innerHTML = `
            <div class="vs-empty-box" style="padding:20px 10px;">
              <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" style="color:#71717a;"><polyline points="22 12 16 12 14 15 10 15 8 12 2 12"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/></svg>
              <h3 style="font-size:15.5px;margin:8px 0 4px;">Not shared with anyone yet.</h3>
              <p style="margin:0;font-size:13px;">Discord roles you share this with will appear here.</p>
            </div>`;
          return;
        }}
        sharedListEl.innerHTML = acc.shared_roles.map((entry, idx) => {{
          const r = ROLES_BY_ID[String(entry.role_id)];
          const rName = r ? r.name : ("role-" + entry.role_id);
          const rColor = r ? r.color : "#99aab5";
          return `
            <div class="vs-shared-row">
              <span style="display:inline-flex;align-items:center;gap:8px;font-size:13.5px;font-weight:550;">
                <span class="vs-role-dot" style="background:${{esc(rColor)}};"></span>@${{esc(rName)}}
              </span>
              <div style="display:flex;align-items:center;gap:6px;">
                <select class="vs-select" style="width:auto;padding:5px 9px;font-size:12.5px;" data-shared-lvl="${{idx}}" ${{CAN_EDIT ? "" : "disabled"}}>
                  <option value="reviewer"${{entry.access === "reviewer" ? " selected" : ""}}>Reviewer</option>
                  <option value="editor"${{entry.access === "editor" ? " selected" : ""}}>Editor</option>
                </select>
                ${{CAN_EDIT ? `<button type="button" class="vs-opt-del" data-shared-rm="${{idx}}">×</button>` : ""}}
              </div>
            </div>`;
        }}).join("");
        sharedListEl.querySelectorAll("[data-shared-lvl]").forEach(sel => {{
          sel.addEventListener("change", () => {{
            ensureAccessObj().shared_roles[Number(sel.getAttribute("data-shared-lvl"))].access = sel.value;
          }});
        }});
        sharedListEl.querySelectorAll("[data-shared-rm]").forEach(btn => {{
          btn.addEventListener("click", () => {{
            ensureAccessObj().shared_roles.splice(Number(btn.getAttribute("data-shared-rm")), 1);
            renderSharedRoles();
          }});
        }});
      }}

      if (openShareBtn && shareModal) {{
        openShareBtn.addEventListener("click", () => {{
          renderSharedRoles();
          shareModal.classList.add("is-open");
          shareModal.setAttribute("aria-hidden", "false");
        }});
      }}
      if (closeShareBtn && shareModal) {{
        closeShareBtn.addEventListener("click", () => {{
          shareModal.classList.remove("is-open");
          shareModal.setAttribute("aria-hidden", "true");
        }});
      }}
      if (shareModal) {{
        shareModal.addEventListener("click", e => {{ if (e.target === shareModal) shareModal.classList.remove("is-open"); }});
      }}
      if (shareSearch && sharePicker && shareMenu && CAN_EDIT) {{
        shareSearch.addEventListener("focus", (e) => {{ e.stopPropagation(); sharePicker.classList.add("is-open"); }});
        shareSearch.addEventListener("click", (e) => {{ e.stopPropagation(); sharePicker.classList.add("is-open"); }});
        shareSearch.addEventListener("input", () => {{
          const q = shareSearch.value.trim().toLowerCase();
          shareMenu.querySelectorAll("[data-share-add-role]").forEach(opt => {{
            const nm = opt.getAttribute("data-role-name") || "";
            opt.style.display = (!q || nm.includes(q)) ? "" : "none";
          }});
        }});
        shareMenu.querySelectorAll("[data-share-add-role]").forEach(opt => {{
          opt.addEventListener("click", (e) => {{
            e.stopPropagation();
            const rid = String(opt.getAttribute("data-share-add-role"));
            const acc = ensureAccessObj();
            if (!acc.shared_roles.some(x => String(x.role_id) === rid)) {{
              acc.shared_roles.push({{ role_id: rid, access: "reviewer" }});
              renderSharedRoles();
            }}
            sharePicker.classList.remove("is-open");
            shareSearch.value = "";
          }});
        }});
      }}
      if (shareSaveBtn) {{
        shareSaveBtn.addEventListener("click", async () => {{
          const acc = ensureAccessObj();
          if (shareGeneral) acc.general = shareGeneral.value;
          if (shareGeneralRole) acc.general_role = shareGeneralRole.value;
          const ok = await saveNow();
          if (ok) {{
            showToast("Application access saved!");
            if (shareModal) shareModal.classList.remove("is-open");
          }}
        }});
      }}

      // Close open popovers on outside click
      document.addEventListener("click", () => {{
        document.querySelectorAll(".vs-type-dd.is-open, .vs-role-picker.is-open").forEach(el => el.classList.remove("is-open"));
      }});

      renderQuestions();
      renderSharedRoles();
    }})();
    </script>
    """


def register_staff_apps_routes(
    server: TicketDashboardServer, app: web.Application
) -> None:
    """Attach public `/apply` and staff `/dashboard/{guild_id}/applications` routes."""
    if any(r.canonical == "/apply/{guild_id}" for r in app.router.resources()):
        return

    from erlc_bot.dashboard import _layout_page

    async def _check_applicant_membership(
        guild: discord.Guild, session: DashboardSession
    ) -> tuple[bool, discord.Member | None]:
        if is_bot_owner(session.user_id, server.bot):
            member, _ = await server._resolve_guild_member(guild, session.user_id)
            return True, member
        member, confirmed_missing = await server._resolve_guild_member(
            guild, session.user_id
        )
        if confirmed_missing:
            return False, None
        if member is not None:
            return True, member
        in_oauth = any(
            str(g.get("id")) == str(guild.id) for g in (session.guilds or [])
        )
        return in_oauth, None

    def _resolve_form_access_level(
        *,
        is_admin: bool,
        is_manager: bool,
        is_staff: bool,
        member: discord.Member | None,
        form: dict[str, Any],
    ) -> str:
        """Return ``'editor'``, ``'reviewer'``, or ``'none'`` for a user on ``form``."""
        if is_admin or is_manager:
            return "editor"
        settings = _as_dict(form.get("settings"))
        access = _as_dict(settings.get("access"))
        member_rids = {str(rid) for rid in _member_role_ids(member)}
        best = "none"
        for entry in access.get("shared_roles") or []:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("role_id") or "") in member_rids:
                lvl = str(entry.get("access") or "reviewer").lower()
                if lvl == "editor":
                    return "editor"
                if lvl == "reviewer":
                    best = "reviewer"
        general = str(access.get("general") or "staff").lower()
        general_role = str(access.get("general_role") or "reviewer").lower()
        if general == "anyone_with_link":
            if general_role == "editor":
                return "editor"
            best = "reviewer"
        elif general == "staff" and is_staff:
            if general_role == "editor":
                return "editor"
            best = "reviewer"
        return best

    async def _check_applicant_eligibility(
        guild: discord.Guild,
        form: dict[str, Any],
        session: DashboardSession,
        member_obj: discord.Member | None,
        store: StaffOpsStore,
    ) -> tuple[int, str] | None:
        """Return ``(http_status, message)`` if applicant cannot submit, else ``None``."""
        settings = _as_dict(form.get("settings"))
        member_rids = {str(rid) for rid in _member_role_ids(member_obj)}

        blacklisted = set(settings.get("blacklisted_roles") or [])
        if blacklisted and (member_rids & blacklisted):
            return 403, "You hold a role that is not permitted to submit this form."

        required = set(settings.get("required_roles") or [])
        if required and not (member_rids & required):
            return 403, "You do not have the required Discord role to submit this form."

        min_age = int(settings.get("min_member_age_days") or 0)
        if min_age > 0 and member_obj is not None:
            joined_at = getattr(member_obj, "joined_at", None)
            if isinstance(joined_at, datetime):
                joined_utc = (
                    joined_at.replace(tzinfo=timezone.utc)
                    if joined_at.tzinfo is None
                    else joined_at.astimezone(timezone.utc)
                )
                age_days = (datetime.now(timezone.utc) - joined_utc).total_seconds() / 86400.0
                if age_days < min_age:
                    return (
                        403,
                        f"You must be a member of {guild.name} for at least {min_age} day{'s' if min_age != 1 else ''} to apply.",
                    )

        prior = await server.bot.db.run(
            store.list_submissions,
            guild.id,
            form_id=int(form["id"]),
            user_id=session.user_id,
            limit=20,
        )
        if not bool(settings.get("allow_multiple", False)):
            if any(str(s["status"]).lower() in {"pending", "interview"} for s in prior):
                return 409, "You already have a pending submission awaiting review for this form."

        cooldown_days = int(settings.get("cooldown_days") or 0)
        if cooldown_days > 0:
            now_ts = time.time()
            cooldown_secs = cooldown_days * 86400.0
            for s in prior:
                rev_at = s.get("reviewed_at")
                if isinstance(rev_at, (int, float)) and rev_at > 0:
                    if (now_ts - float(rev_at)) < cooldown_secs:
                        return (
                            429,
                            f"You must wait {cooldown_days} day{'s' if cooldown_days != 1 else ''} after a review before applying again.",
                        )
        return None

    async def handle_apply_index(request: web.Request) -> web.StreamResponse:
        guild_id = _parse_int_id(request.match_info.get("guild_id"))
        if guild_id is None:
            raise web.HTTPNotFound(text="Server not found.")
        guild = server.bot.get_guild(guild_id)
        if guild is None:
            raise web.HTTPNotFound(text="Server not found.")

        session = await server._get_session_async(request)
        store = get_staff_ops_store(server.bot.db)
        forms = await server.bot.db.run(store.list_forms, guild_id, enabled_only=True)

        login_prompt = ""
        if session is None:
            next_q = quote(f"/apply/{guild_id}", safe="/")
            login_prompt = (
                '<div class="alert alert-info" style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;">'
                "<span>Sign in with Discord to submit an application.</span>"
                f'<a class="btn btn-primary btn-sm" href="/auth/login?next={next_q}">Log in with Discord</a>'
                "</div>"
            )

        if forms:
            cards = []
            for f in forms:
                settings = _as_dict(f.get("settings"))
                accent = _normalize_accent_color(settings.get("accent_color"))
                ft_label = FORM_TYPE_LABELS.get(str(f.get("form_type") or "application"), "Application")
                desc_html = (
                    f'<p class="muted" style="font-size:13.5px;margin:0;">{html.escape(f["description"])}</p>'
                    if f.get("description")
                    else ""
                )
                q_count = len(f["questions"])
                cards.append(
                    f"""
                    <div class="vs-form-card" style="--vs-accent:{html.escape(accent)};">
                      <div class="vs-card-accent"></div>
                      <div class="vs-form-card-body">
                        <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;">
                          <span class="vs-type-badge">{html.escape(ft_label)}</span>
                          <span class="pill pill-open">Open</span>
                        </div>
                        <div class="card-title">{html.escape(f['name'])}</div>
                        {desc_html}
                        <div class="pills" style="margin-top:auto;">
                          <span class="pill">{q_count} question{"s" if q_count != 1 else ""}</span>
                        </div>
                        <div>
                          <a class="vs-btn-emerald" style="width:100%;" href="/apply/{guild_id}/{f['id']}">Start {html.escape(ft_label)} →</a>
                        </div>
                      </div>
                    </div>
                    """
                )
            forms_html = f'<div class="vs-forms-grid">{"".join(cards)}</div>'
        else:
            forms_html = '<div class="empty">There are currently no open department applications for this server.</div>'

        body = f"""
        {_STUDIO_CSS}
        <div class="section-head" style="margin-top:0;">
          <div>
            <h1>Staff Applications — {html.escape(guild.name)}</h1>
            <p class="muted" style="margin:4px 0 0;">Select an open form or department below to apply.</p>
          </div>
        </div>
        {login_prompt}
        {forms_html}
        """
        return web.Response(
            text=_layout_page(
                title=f"Apply — {guild.name}",
                body_html=body,
                session=session,
                is_owner=server._is_owner_session(session),
            ),
            content_type="text/html",
        )

    async def handle_apply_form_get(request: web.Request) -> web.StreamResponse:
        guild_id = _parse_int_id(request.match_info.get("guild_id"))
        form_id = _parse_int_id(request.match_info.get("form_id"))
        if guild_id is None or form_id is None:
            raise web.HTTPNotFound(text="Application form not found.")

        session = await server._get_session_async(request)
        if session is None:
            next_path = quote(f"/apply/{guild_id}/{form_id}", safe="/")
            raise web.HTTPFound(f"/auth/login?next={next_path}")

        guild = server.bot.get_guild(guild_id)
        if guild is None:
            raise web.HTTPNotFound(text="Server not found.")

        store = get_staff_ops_store(server.bot.db)
        form = await server.bot.db.run(store.get_form, form_id)
        if form is None or str(form["guild_id"]) != str(guild_id) or not form["enabled"]:
            body = (
                '<div class="alert">This application form does not exist or is currently closed.</div>'
                f'<a class="btn btn-ghost" href="/apply/{guild_id}">← Back to Applications</a>'
            )
            return web.Response(
                status=404,
                text=_layout_page(
                    title="Application Closed",
                    body_html=body,
                    session=session,
                    is_owner=server._is_owner_session(session),
                ),
                content_type="text/html",
            )

        settings = _as_dict(form.get("settings"))
        is_member, member_obj = await _check_applicant_membership(guild, session)
        if bool(settings.get("require_discord_member", True)) and not is_member:
            body = (
                f'<div class="alert">You must be a member of <strong>{html.escape(guild.name)}</strong> to submit an application.</div>'
                f'<a class="btn btn-ghost" href="/apply/{guild_id}">← Back</a>'
            )
            return web.Response(
                status=403,
                text=_layout_page(
                    title="Server Membership Required",
                    body_html=body,
                    session=session,
                    is_owner=server._is_owner_session(session),
                ),
                content_type="text/html",
            )

        blocked = await _check_applicant_eligibility(
            guild, form, session, member_obj, store
        )
        if blocked is not None:
            code, msg = blocked
            body = (
                f'<div class="alert">{html.escape(msg)}</div>'
                f'<a class="btn btn-ghost" href="/apply/{guild_id}">← Back to Applications</a>'
            )
            return web.Response(
                status=code,
                text=_layout_page(
                    title=f"{form['name']} — {guild.name}",
                    body_html=body,
                    session=session,
                    is_owner=server._is_owner_session(session),
                ),
                content_type="text/html",
            )

        body = _render_public_apply_form_html(guild, form, session)
        return web.Response(
            text=_layout_page(
                title=f"{form['name']} — {guild.name}",
                body_html=body,
                session=session,
                is_owner=server._is_owner_session(session),
            ),
            content_type="text/html",
        )

    async def handle_apply_form_post(request: web.Request) -> web.StreamResponse:
        guild_id = _parse_int_id(request.match_info.get("guild_id"))
        form_id = _parse_int_id(request.match_info.get("form_id"))
        if guild_id is None or form_id is None:
            raise web.HTTPNotFound(text="Application form not found.")

        session = await server._get_session_async(request)
        if session is None:
            next_path = quote(f"/apply/{guild_id}/{form_id}", safe="/")
            raise web.HTTPFound(f"/auth/login?next={next_path}")

        guild = server.bot.get_guild(guild_id)
        if guild is None:
            raise web.HTTPNotFound(text="Server not found.")

        post_data = await request.post()
        submitted_csrf = str(post_data.get("csrf_token", "")).strip()
        if not submitted_csrf or not hmac.compare_digest(
            submitted_csrf, session.csrf_token
        ):
            raise web.HTTPForbidden(text="Invalid CSRF token.")

        store = get_staff_ops_store(server.bot.db)
        form = await server.bot.db.run(store.get_form, form_id)
        if form is None or str(form["guild_id"]) != str(guild_id) or not form["enabled"]:
            raise web.HTTPNotFound(text="Application form not found or closed.")

        settings = _as_dict(form.get("settings"))
        is_member, member_obj = await _check_applicant_membership(guild, session)
        if bool(settings.get("require_discord_member", True)) and not is_member:
            raise web.HTTPForbidden(
                text="You must be a member of this server to submit an application."
            )

        blocked = await _check_applicant_eligibility(
            guild, form, session, member_obj, store
        )
        if blocked is not None:
            code, msg = blocked
            body = _render_public_apply_form_html(guild, form, session, error_msg=msg)
            return web.Response(
                status=code,
                text=_layout_page(
                    title=f"{form['name']} — {guild.name}",
                    body_html=body,
                    session=session,
                    is_owner=server._is_owner_session(session),
                ),
                content_type="text/html",
            )

        q_items = list(form.get("question_items") or [])
        if not q_items and form.get("questions"):
            q_items = normalize_question_items(form["questions"])

        answers: list[dict[str, str]] = []
        prefill: dict[int, Any] = {}
        error_msg = ""

        for idx, q in enumerate(q_items):
            q_title = str(q.get("title") or f"Question {idx + 1}")
            q_type = str(q.get("type") or "short_text")
            q_req = bool(q.get("required", True))
            field_name = f"q_{idx}"

            if q_type == "checkbox":
                raw_vals = [
                    str(v).strip()[:MAX_ANSWER_LENGTH]
                    for v in post_data.getall(field_name, [])
                    if str(v).strip()
                ]
                prefill[idx] = raw_vals
                val = ", ".join(raw_vals)[:MAX_ANSWER_LENGTH]
            else:
                val = str(post_data.get(field_name, "")).strip()[:MAX_ANSWER_LENGTH]
                prefill[idx] = val

            if q_req and not val:
                error_msg = "Please answer all required questions before submitting."
            elif val and q_type == "number":
                try:
                    float(val)
                except ValueError:
                    error_msg = f"Question {idx + 1} must be a valid number."
            answers.append({"question": q_title, "answer": val})

        if error_msg:
            body = _render_public_apply_form_html(
                guild,
                form,
                session,
                error_msg=error_msg,
                prefill=prefill,
            )
            return web.Response(
                status=400,
                text=_layout_page(
                    title=f"{form['name']} — {guild.name}",
                    body_html=body,
                    session=session,
                    is_owner=server._is_owner_session(session),
                ),
                content_type="text/html",
            )

        sub = await server.bot.db.run(
            store.create_submission,
            guild_id,
            form_id,
            session.user_id,
            session.global_name or session.username,
            answers,
        )
        await post_application_review_card(
            server.bot,
            guild,
            form,
            sub,
            applicant=member_obj,
        )
        await _send_responder_copy_dm(
            server.bot,
            guild,
            form,
            sub,
            applicant=member_obj,
        )

        accent = _normalize_accent_color(settings.get("accent_color"))
        sub_message = str(form.get("submission_message") or DEFAULT_SUBMISSION_MESSAGE)
        body = f"""
        {_STUDIO_CSS}
        <div class="vs-stack" style="--vs-accent:{html.escape(accent)};">
          <div class="vs-card">
            <div class="vs-card-accent"></div>
            <div class="vs-card-body">
              <div class="alert alert-ok" style="margin-bottom:14px;">
                Your <strong>{html.escape(form['name'])}</strong> response (<strong>#{sub['id']}</strong>) has been submitted!
              </div>
              <p style="margin:0 0 18px;font-size:15px;color:#e4e4e7;line-height:1.55;">
                {html.escape(sub_message)}
              </p>
              <div style="display:flex;gap:10px;flex-wrap:wrap;">
                <a class="vs-btn-emerald" href="/apply/{guild_id}">← Back to Forms</a>
                <a class="vs-btn-dark" href="/dashboard/{guild_id}">Open Server Dashboard</a>
              </div>
            </div>
          </div>
        </div>
        """
        return web.Response(
            text=_layout_page(
                title=f"Response Submitted — {guild.name}",
                body_html=body,
                session=session,
                is_owner=server._is_owner_session(session),
            ),
            content_type="text/html",
        )

    async def _resolve_dashboard_guild_context(
        request: web.Request,
        *,
        guild_id: int,
        api: bool = False,
    ) -> tuple[
        DashboardSession,
        discord.Guild,
        discord.Member | None,
        bool,
        bool,
        bool,
    ]:
        session = await server._get_session_async(request)
        if session is None:
            if api:
                raise web.HTTPUnauthorized(
                    text=json.dumps({"error": "Authentication required."}),
                    content_type="application/json",
                )
            next_path = quote(request.path, safe="/")
            raise web.HTTPFound(f"/auth/login?next={next_path}")

        oauth_guild = next(
            (g for g in session.guilds if str(g.get("id")) == str(guild_id)),
            None,
        )
        guild = server.bot.get_guild(guild_id)
        owner_override = is_bot_owner(session.user_id, server.bot)
        if guild is None or (oauth_guild is None and not owner_override):
            if api:
                raise web.HTTPNotFound(
                    text=json.dumps({"error": "Server not found."}),
                    content_type="application/json",
                )
            raise web.HTTPNotFound(text="Server not found.")

        is_admin, is_staff, _ = await server._allowed_categories_for_user_async(
            guild, session.user_id, oauth_guild
        )
        member, _ = await server._resolve_guild_member(guild, session.user_id)
        config = server.bot.config_store.get(guild_id)
        is_manager = is_admin or (
            member is not None and is_staff_mod_manager(member, config, bot=server.bot)
        )
        return session, guild, member, is_admin, is_manager, is_staff

    async def handle_dashboard_applications(request: web.Request) -> web.StreamResponse:
        guild_id = _parse_int_id(request.match_info.get("guild_id"))
        if guild_id is None:
            raise web.HTTPNotFound(text="Server not found.")

        session, guild, _member, _is_admin, is_manager, is_staff = (
            await _resolve_dashboard_guild_context(request, guild_id=guild_id)
        )
        if not (is_staff or is_manager):
            raise web.HTTPForbidden(text="Staff access is required to view applications.")

        store = get_staff_ops_store(server.bot.db)
        forms = await server.bot.db.run(store.list_forms, guild_id, enabled_only=False)
        submissions = await server.bot.db.run(store.list_submissions, guild_id, limit=50)
        counts_by_form = await server.bot.db.run(store.count_submissions_by_form, guild_id)

        body = _render_applications_overview_html(
            guild,
            forms,
            submissions,
            counts_by_form,
            session=session,
            is_manager=is_manager,
            base_url=server.base_url,
        )
        return web.Response(
            text=_layout_page(
                title=f"Applications — {guild.name}",
                body_html=body,
                session=session,
                is_owner=server._is_owner_session(session),
            ),
            content_type="text/html",
        )

    async def handle_dashboard_form_studio(request: web.Request) -> web.StreamResponse:
        guild_id = _parse_int_id(request.match_info.get("guild_id"))
        form_id = _parse_int_id(request.match_info.get("form_id"))
        if guild_id is None or form_id is None:
            raise web.HTTPNotFound(text="Form not found.")

        session, guild, member, is_admin, is_manager, is_staff = (
            await _resolve_dashboard_guild_context(request, guild_id=guild_id)
        )
        store = get_staff_ops_store(server.bot.db)
        form = await server.bot.db.run(store.get_form, form_id)
        if form is None or str(form["guild_id"]) != str(guild_id):
            raise web.HTTPNotFound(text="Application form not found.")

        access_lvl = _resolve_form_access_level(
            is_admin=is_admin,
            is_manager=is_manager,
            is_staff=is_staff,
            member=member,
            form=form,
        )
        if access_lvl == "none":
            raise web.HTTPForbidden(text="Access denied for this application form.")

        submissions = await server.bot.db.run(
            store.list_submissions, guild_id, form_id=form_id, limit=150
        )
        channels = _collect_guild_channels(guild)
        roles = _collect_guild_roles(guild)

        body = _render_form_studio_html(
            guild,
            form,
            submissions,
            channels=channels,
            roles=roles,
            session=session,
            can_edit=(access_lvl == "editor"),
            can_review=(access_lvl in {"editor", "reviewer"}),
            base_url=server.base_url,
        )
        return web.Response(
            text=_layout_page(
                title=f"{form['name']} — Form Studio — {guild.name}",
                body_html=body,
                session=session,
                is_owner=server._is_owner_session(session),
            ),
            content_type="text/html",
        )

    async def _read_json_or_form_payload(request: web.Request) -> dict[str, Any]:
        if request.content_type == "application/json":
            try:
                raw_json = await request.json()
            except Exception:
                raise web.HTTPBadRequest(
                    text=json.dumps({"error": "Invalid JSON body."}),
                    content_type="application/json",
                ) from None
            return raw_json if isinstance(raw_json, dict) else {}
        form_data = await request.post()
        return {str(k): v for k, v in form_data.items()}

    def _verify_api_csrf(
        request: web.Request, session: DashboardSession, payload: dict[str, Any] | None = None
    ) -> bool:
        submitted_csrf = str(
            request.headers.get("X-CSRF-Token")
            or (payload.get("csrf_token") if isinstance(payload, dict) else "")
            or ""
        ).strip()
        return bool(submitted_csrf) and hmac.compare_digest(
            submitted_csrf, session.csrf_token
        )

    async def handle_api_applications_forms(request: web.Request) -> web.StreamResponse:
        guild_id = _parse_int_id(request.match_info.get("guild_id"))
        if guild_id is None:
            raise web.HTTPNotFound(text="Server not found.")

        session, _guild, _member, _is_admin, is_manager, _is_staff = (
            await _resolve_dashboard_guild_context(request, guild_id=guild_id, api=True)
        )
        if not is_manager:
            return web.json_response(
                {"error": "Admin or Mod Manager access required."}, status=403
            )

        payload = await _read_json_or_form_payload(request)
        if not _verify_api_csrf(request, session, payload):
            return web.json_response({"error": "Invalid CSRF token."}, status=403)

        store = get_staff_ops_store(server.bot.db)
        action = str(payload.get("action") or "create").strip().lower()

        if action == "toggle":
            fid = _parse_int_id(payload.get("form_id"))
            if fid is None:
                return web.json_response({"error": "Invalid form_id."}, status=400)
            enabled_arg = (
                bool(payload["enabled"])
                if "enabled" in payload and payload["enabled"] is not None
                else None
            )
            updated = await server.bot.db.run(
                store.toggle_form, guild_id, fid, enabled=enabled_arg
            )
            if updated is None:
                return web.json_response({"error": "Form not found."}, status=404)
            return web.json_response({"ok": True, "form": updated})

        if action == "delete":
            fid = _parse_int_id(payload.get("form_id"))
            if fid is None:
                return web.json_response({"error": "Invalid form_id."}, status=400)
            deleted = await server.bot.db.run(store.delete_form, guild_id, fid)
            if not deleted:
                return web.json_response({"error": "Form not found."}, status=404)
            return web.json_response({"ok": True, "deleted": True})

        # Create form (supports both legacy questions list/str AND Studio Create Modal)
        name = str(payload.get("name") or "").strip()
        description = str(payload.get("description") or "").strip()
        form_type = str(payload.get("form_type") or "application").strip().lower()
        submission_message = str(
            payload.get("submission_message") or DEFAULT_SUBMISSION_MESSAGE
        ).strip()
        raw_q = payload.get("questions")
        questions_arg: list[Any]
        if isinstance(raw_q, list):
            questions_arg = raw_q
        elif isinstance(raw_q, str):
            if "|" in raw_q and "\n" not in raw_q:
                questions_arg = [q.strip() for q in raw_q.split("|") if q.strip()]
            else:
                questions_arg = [q.strip() for q in raw_q.splitlines() if q.strip()]
        else:
            questions_arg = []

        allow_empty = bool(payload.get("allow_empty_questions")) or (
            "questions" not in payload and "form_type" in payload
        )
        if not name or (not questions_arg and not allow_empty):
            return web.json_response(
                {"error": "Form name and at least one question are required."},
                status=400,
            )

        rev_ch = _parse_int_id(payload.get("review_channel_id"))
        acc_role = _parse_int_id(payload.get("accepted_role_id"))
        settings_arg = payload.get("settings") if isinstance(payload.get("settings"), dict) else None
        created = await server.bot.db.run(
            store.create_form,
            guild_id,
            name,
            questions_arg,
            description=description,
            form_type=form_type,
            submission_message=submission_message,
            settings=settings_arg,
            review_channel_id=rev_ch,
            accepted_role_id=acc_role,
            allow_empty_questions=allow_empty,
        )
        return web.json_response({"ok": True, "form": created}, status=201)

    async def handle_api_update_form(request: web.Request) -> web.StreamResponse:
        guild_id = _parse_int_id(request.match_info.get("guild_id"))
        form_id = _parse_int_id(request.match_info.get("form_id"))
        if guild_id is None or form_id is None:
            return web.json_response({"error": "Form not found."}, status=404)

        session, _guild, member, is_admin, is_manager, is_staff = (
            await _resolve_dashboard_guild_context(request, guild_id=guild_id, api=True)
        )
        store = get_staff_ops_store(server.bot.db)
        existing = await server.bot.db.run(store.get_form, form_id)
        if existing is None or str(existing["guild_id"]) != str(guild_id):
            return web.json_response({"error": "Form not found."}, status=404)

        access_lvl = _resolve_form_access_level(
            is_admin=is_admin,
            is_manager=is_manager,
            is_staff=is_staff,
            member=member,
            form=existing,
        )
        if access_lvl != "editor":
            return web.json_response({"error": "Editor access required."}, status=403)

        payload = await _read_json_or_form_payload(request)
        if not _verify_api_csrf(request, session, payload):
            return web.json_response({"error": "Invalid CSRF token."}, status=403)

        update_kwargs: dict[str, Any] = {}
        if "name" in payload and isinstance(payload["name"], str):
            update_kwargs["name"] = payload["name"]
        if "description" in payload and isinstance(payload["description"], str):
            update_kwargs["description"] = payload["description"]
        if "form_type" in payload and isinstance(payload["form_type"], str):
            update_kwargs["form_type"] = payload["form_type"]
        if "enabled" in payload and payload["enabled"] is not None:
            update_kwargs["enabled"] = bool(payload["enabled"])
        if "submission_message" in payload and isinstance(payload["submission_message"], str):
            update_kwargs["submission_message"] = payload["submission_message"]
        if "questions" in payload and isinstance(payload["questions"], list):
            update_kwargs["questions"] = payload["questions"]
        if "review_channel_id" in payload:
            update_kwargs["review_channel_id"] = payload["review_channel_id"]
        if "accepted_role_id" in payload:
            update_kwargs["accepted_role_id"] = payload["accepted_role_id"]
        if "settings" in payload and isinstance(payload["settings"], dict):
            update_kwargs["settings"] = payload["settings"]

        updated = await server.bot.db.run(
            store.update_form, guild_id, form_id, **update_kwargs
        )
        if updated is None:
            return web.json_response({"error": "Form not found."}, status=404)
        return web.json_response({"ok": True, "form": updated})

    async def handle_api_delete_form(request: web.Request) -> web.StreamResponse:
        guild_id = _parse_int_id(request.match_info.get("guild_id"))
        form_id = _parse_int_id(request.match_info.get("form_id"))
        if guild_id is None or form_id is None:
            return web.json_response({"error": "Form not found."}, status=404)

        session, _guild, member, is_admin, is_manager, is_staff = (
            await _resolve_dashboard_guild_context(request, guild_id=guild_id, api=True)
        )
        store = get_staff_ops_store(server.bot.db)
        existing = await server.bot.db.run(store.get_form, form_id)
        if existing is None or str(existing["guild_id"]) != str(guild_id):
            return web.json_response({"error": "Form not found."}, status=404)

        access_lvl = _resolve_form_access_level(
            is_admin=is_admin,
            is_manager=is_manager,
            is_staff=is_staff,
            member=member,
            form=existing,
        )
        if access_lvl != "editor":
            return web.json_response({"error": "Editor access required."}, status=403)

        if not _verify_api_csrf(request, session):
            return web.json_response({"error": "Invalid CSRF token."}, status=403)

        deleted = await server.bot.db.run(store.delete_form, guild_id, form_id)
        if not deleted:
            return web.json_response({"error": "Form not found."}, status=404)
        return web.json_response({"ok": True, "deleted": True})

    async def handle_api_decide_submission(request: web.Request) -> web.StreamResponse:
        guild_id = _parse_int_id(request.match_info.get("guild_id"))
        sub_id = _parse_int_id(request.match_info.get("sub_id"))
        if guild_id is None or sub_id is None:
            return web.json_response({"error": "Submission not found."}, status=404)

        session, guild, member, is_admin, is_manager, is_staff = (
            await _resolve_dashboard_guild_context(request, guild_id=guild_id, api=True)
        )
        payload = await _read_json_or_form_payload(request)
        if not _verify_api_csrf(request, session, payload):
            return web.json_response({"error": "Invalid CSRF token."}, status=403)

        store = get_staff_ops_store(server.bot.db)
        sub = await server.bot.db.run(store.get_submission, sub_id)
        if sub is None or str(sub["guild_id"]) != str(guild_id):
            return web.json_response({"error": "Submission not found."}, status=404)
        form = await server.bot.db.run(store.get_form, int(sub["form_id"])) or {
            "settings": {}
        }
        access_lvl = _resolve_form_access_level(
            is_admin=is_admin,
            is_manager=is_manager,
            is_staff=is_staff,
            member=member,
            form=form,
        )
        if access_lvl not in {"editor", "reviewer"}:
            return web.json_response({"error": "Reviewer access required."}, status=403)

        action = str(payload.get("action") or "").strip().lower()
        note = str(payload.get("note") or "").strip()
        result = await apply_submission_decision(
            server.bot,
            guild,
            sub_id,
            action,
            reviewer_id=session.user_id,
            reviewer_display=session.global_name or session.username,
            note=note,
        )
        status_code = int(result.get("status_code") or (200 if result.get("ok") else 400))
        return web.json_response(result, status=status_code)

    app.router.add_get("/apply/{guild_id}", handle_apply_index)
    app.router.add_get("/apply/{guild_id}/{form_id}", handle_apply_form_get)
    app.router.add_post("/apply/{guild_id}/{form_id}", handle_apply_form_post)
    app.router.add_get(
        "/dashboard/{guild_id}/applications", handle_dashboard_applications
    )
    app.router.add_get(
        "/dashboard/{guild_id}/applications/{form_id}", handle_dashboard_form_studio
    )
    app.router.add_post(
        "/api/dashboard/{guild_id}/applications/forms", handle_api_applications_forms
    )
    app.router.add_put(
        "/api/dashboard/{guild_id}/applications/forms/{form_id}",
        handle_api_update_form,
    )
    app.router.add_post(
        "/api/dashboard/{guild_id}/applications/forms/{form_id}",
        handle_api_update_form,
    )
    app.router.add_delete(
        "/api/dashboard/{guild_id}/applications/forms/{form_id}",
        handle_api_delete_form,
    )
    app.router.add_post(
        "/api/dashboard/{guild_id}/applications/submissions/{sub_id}/decide",
        handle_api_decide_submission,
    )


# ----------------------------------------------------------------------
# LOA Overlap Helper (used by Staff Profile & Weekly Quota Digest)
# ----------------------------------------------------------------------


def estimate_loa_end_ts(loa: dict[str, Any]) -> float:
    """Estimate the UTC epoch timestamp when an LOA ends from its ``duration_text``."""
    created_at = float(loa.get("created_at") or 0.0)
    reviewed_at = loa.get("reviewed_at")
    anchor = (
        max(created_at, float(reviewed_at))
        if isinstance(reviewed_at, (int, float)) and reviewed_at > 0
        else created_at
    )
    text = str(loa.get("duration_text") or "").strip()

    # Explicit ISO dates (e.g. "2026-12-20 to 2026-12-28")
    iso_dates = _ISO_DATE_RE.findall(text)
    if iso_dates:
        parsed_ends: list[float] = []
        for raw_d in iso_dates:
            try:
                dt = datetime.fromisoformat(raw_d).replace(
                    hour=23, minute=59, second=59, tzinfo=timezone.utc
                )
                parsed_ends.append(dt.timestamp())
            except ValueError:
                pass
        if parsed_ends:
            return max(anchor, max(parsed_ends))

    total_seconds = 0.0
    for match in _DURATION_TOKEN_RE.finditer(text):
        amount = float(match.group(1))
        unit = match.group(2).lower()
        if unit.startswith("mo"):
            total_seconds += amount * 30 * 86400.0
        elif unit.startswith("w"):
            total_seconds += amount * 7 * 86400.0
        elif unit.startswith("d"):
            total_seconds += amount * 86400.0
        elif unit.startswith("h"):
            total_seconds += amount * 3600.0

    if total_seconds <= 0:
        total_seconds = float(DEFAULT_LOA_DURATION_SECONDS)
    return anchor + total_seconds


def is_loa_overlapping_window(
    loa: dict[str, Any], window_start: float, window_end: float
) -> bool:
    """Return True if an approved LOA overlaps ``[window_start, window_end]``."""
    if str(loa.get("status") or "").strip().lower() != "approved":
        return False
    loa_start = float(loa.get("created_at") or 0.0)
    loa_end = estimate_loa_end_ts(loa)
    return loa_start <= window_end and loa_end >= window_start


# ----------------------------------------------------------------------
# 3. Unified Staff Profile (/staff profile [member])
# ----------------------------------------------------------------------


def _query_user_session_stats(
    db: BotDatabase, guild_id: int, user_id: int, *, since_ts: float
) -> dict[str, int]:
    with db._lock:
        try:
            all_hosted = db._conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM session_history
                WHERE guild_id = ? AND event_type = 'start' AND host_id = ?
                """,
                (int(guild_id), int(user_id)),
            ).fetchone()
            recent_hosted = db._conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM session_history
                WHERE guild_id = ? AND event_type = 'start' AND host_id = ? AND created_at >= ?
                """,
                (int(guild_id), int(user_id), float(since_ts)),
            ).fetchone()
            cohosted = db._conn.execute(
                """
                SELECT COUNT(*) AS cnt FROM session_history
                WHERE guild_id = ? AND event_type = 'start' AND cohost_id = ?
                """,
                (int(guild_id), int(user_id)),
            ).fetchone()
        except sqlite3.OperationalError:
            return {"hosted_all": 0, "hosted_7d": 0, "cohosted_all": 0}
    return {
        "hosted_all": int(all_hosted["cnt"]) if all_hosted is not None else 0,
        "hosted_7d": int(recent_hosted["cnt"]) if recent_hosted is not None else 0,
        "cohosted_all": int(cohosted["cnt"]) if cohosted is not None else 0,
    }


async def build_staff_profile_embed(
    bot: Any,
    guild: discord.Guild,
    member: discord.abc.User | Any,
    *,
    now: float | None = None,
) -> discord.Embed:
    """Build a unified staff profile embed combining shifts, LOA, infractions, feedback, and SSU stats."""
    ts = time.time() if now is None else float(now)
    window_start = ts - QUOTA_WINDOW_SECONDS
    config = bot.config_store.get(guild.id) if hasattr(bot, "config_store") else None
    quota_minutes = (
        int(getattr(config, "shift_quota_minutes", DEFAULT_SHIFT_QUOTA_MINUTES))
        if config is not None
        else DEFAULT_SHIFT_QUOTA_MINUTES
    )

    store = get_staff_ops_store(bot.db)
    shift_summary: dict[str, Any] = await bot.db.run(
        bot.db.get_user_shift_summary,
        guild.id,
        member.id,
        quota_since_ts=window_start,
        recent_limit=5,
        now=ts,
    )
    loas: list[dict[str, Any]] = await bot.db.run(
        bot.db.list_loas, guild.id, user_id=member.id, limit=15
    )
    all_infractions: list[dict[str, Any]] = await bot.db.run(
        _list_infractions_with_expiry, bot.db, guild.id, member.id, limit=100
    )
    feedback_summary: dict[str, Any] = await bot.db.run(
        store.get_staff_feedback_summary, guild.id, member.id
    )
    ssu_stats: dict[str, int] = await bot.db.run(
        _query_user_session_stats, bot.db, guild.id, member.id, since_ts=window_start
    )

    # Duty status & shifts
    active_shift = shift_summary.get("active_shift")
    if active_shift is not None and active_shift.break_started_at is not None:
        duty_status = f"☕ On Break (since <t:{int(active_shift.break_started_at)}:R>)"
    elif active_shift is not None:
        duty_status = f"🟢 On Duty (since <t:{int(active_shift.started_at)}:R>)"
    else:
        duty_status = "⚫ Offline"

    period_secs = float(shift_summary.get("period_shift_seconds") or 0.0)
    total_secs = float(shift_summary.get("total_shift_seconds") or 0.0)
    shift_count = int(shift_summary.get("shift_count") or 0)

    # Active / approved LOA
    active_loa = next(
        (loa for loa in loas if is_loa_overlapping_window(loa, ts, ts)),
        None,
    )
    excused_loa = active_loa or next(
        (loa for loa in loas if is_loa_overlapping_window(loa, window_start, ts)),
        None,
    )

    if quota_minutes <= 0:
        quota_text = "No Quota Configured"
    else:
        quota_secs = quota_minutes * 60.0
        pct = round((period_secs / quota_secs) * 100)
        if period_secs >= quota_secs:
            quota_text = f"**{pct}%** — ✅ Met ({format_duration_human(period_secs)} / {format_duration_human(quota_secs)})"
        elif excused_loa is not None:
            quota_text = f"**{pct}%** — 🛡️ Excused (Approved LOA)"
        else:
            quota_text = f"**{pct}%** — ⏳ In Progress ({format_duration_human(period_secs)} / {format_duration_human(quota_secs)})"

    # Infractions breakdown
    active_inf = [r for r in all_infractions if is_infraction_active(r, now=ts)]
    voided_inf = [r for r in all_infractions if _is_voided_record(r)]
    expired_inf = [
        r
        for r in all_infractions
        if not _is_voided_record(r) and not is_infraction_active(r, now=ts)
    ]

    if active_inf:
        latest = active_inf[0]
        exp_ts = latest.get("expires_at")
        exp_part = (
            f" • expires <t:{int(exp_ts)}:R>"
            if isinstance(exp_ts, (int, float)) and exp_ts > 0
            else ""
        )
        latest_summary = (
            f"\nLatest: **Case #{latest['case_number']}** ({latest['action_type']}) — "
            f"{_truncate(str(latest['reason']), 120)}{exp_part}"
        )
    else:
        latest_summary = "\nNo active infractions."

    infraction_value = (
        f"Active: **{len(active_inf)}** • Expired: **{len(expired_inf)}** • Voided: **{len(voided_inf)}**"
        f"{latest_summary}"
    )

    # LOA section
    if active_loa is not None:
        loa_value = (
            f"🛡️ **Approved LOA** (#{active_loa['id']})\n"
            f"Duration: **{active_loa['duration_text']}**\n"
            f"Reason: {_truncate(str(active_loa['reason']), 200)}"
        )
    else:
        pending_loa = next(
            (loa for loa in loas if str(loa.get("status") or "").lower() == "pending"),
            None,
        )
        if pending_loa is not None:
            loa_value = (
                f"⏳ Pending LOA (#{pending_loa['id']}) — {pending_loa['duration_text']}"
            )
        else:
            loa_value = "None"

    # Feedback section
    fb_count = int(feedback_summary.get("count") or 0)
    fb_avg = feedback_summary.get("avg_rating")
    if fb_count > 0 and fb_avg is not None:
        stars = "⭐" * max(1, min(5, int(round(float(fb_avg)))))
        feedback_value = (
            f"{stars} **{float(fb_avg):.2f} / 5.00** "
            f"({fb_count} review{'s' if fb_count != 1 else ''})"
        )
    else:
        feedback_value = "No feedback ratings yet."

    # SSU hosting section
    ssu_parts = [
        f"Hosted: **{ssu_stats['hosted_all']}** all-time (**{ssu_stats['hosted_7d']}** in last 7d)"
    ]
    if ssu_stats["cohosted_all"] > 0:
        ssu_parts.append(f"Co-hosted: **{ssu_stats['cohosted_all']}**")
    ssu_value = " • ".join(ssu_parts)

    display_name = (
        getattr(member, "display_name", None)
        or getattr(member, "name", None)
        or f"User {member.id}"
    )
    mention = getattr(member, "mention", f"<@{member.id}>")
    embed = discord.Embed(
        title=f"Staff Profile — {display_name}",
        description=f"{mention} • **Status:** {duty_status}",
        colour=guild_embed_colour(bot, guild.id, APP_PENDING_COLOUR),
        timestamp=datetime.fromtimestamp(ts, tz=timezone.utc),
    )
    avatar_url = _resolve_avatar_url(member)
    if avatar_url:
        embed.set_thumbnail(url=avatar_url)

    embed.add_field(
        name="Shift Activity (7d)",
        value=format_duration_human(period_secs),
        inline=True,
    )
    embed.add_field(
        name="All-Time Shifts",
        value=f"{format_duration_human(total_secs)} ({shift_count} shift{'s' if shift_count != 1 else ''})",
        inline=True,
    )
    embed.add_field(name="Weekly Quota", value=quota_text, inline=False)
    embed.add_field(name="Leave of Absence (LOA)", value=loa_value[:1024], inline=False)
    embed.add_field(name="Infractions", value=infraction_value[:1024], inline=False)
    # Mod Calls (7d) section
    modcall_value = "0 claimed (7d)"
    if getattr(bot, "db", None) is not None and hasattr(bot.db, "_conn"):
        try:
            from erlc_bot.moderation import format_response_seconds, get_moderation_store

            mc = await bot.db.run(
                get_moderation_store(bot.db).get_staff_modcall_stats,
                guild.id,
                member.id,
                since_ts=window_start,
            )
            if mc["claimed"] > 0:
                modcall_value = (
                    f"Claimed: **{mc['claimed']}** • Resolved: **{mc['resolved']}** "
                    f"(Avg: {format_response_seconds(mc['avg_response_seconds'])})"
                )
        except Exception:
            pass

    embed.add_field(name="Staff Feedback", value=feedback_value, inline=True)
    embed.add_field(name="SSU Hosting", value=ssu_value, inline=True)
    embed.add_field(name="Mod Calls (7d)", value=modcall_value, inline=True)

    guild_name = getattr(guild, "name", None) or "Staff Operations"
    embed.set_footer(
        text=f"{guild_name} • Staff Profile • ID {member.id}",
        icon_url=_resolve_guild_icon_url(guild),
    )
    return embed


def attach_staff_profile_command(
    staff_group: app_commands.Group, bot: ErlcBot
) -> app_commands.Command[Any, ..., Any]:
    """Attach `/staff profile [member]` onto the existing `/staff` command group."""
    existing = staff_group.get_command("profile")
    if existing is not None:
        return existing  # type: ignore[return-value]

    @staff_group.command(
        name="profile",
        description="View a unified staff profile (shifts, quota, LOA, infractions, feedback, SSU stats)",
    )
    @app_commands.describe(
        member="Staff member to inspect (defaults to yourself)"
    )
    async def staff_profile_cmd(
        interaction: discord.Interaction,
        member: discord.Member | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "This command can only be used inside a server.",
                ephemeral=True,
            )
            return

        config = bot.config_store.get(interaction.guild.id)
        if not _is_any_staff(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only authorized staff can view staff profiles.",
                ephemeral=True,
            )
            return

        target: discord.abc.User = member if member is not None else interaction.user
        if getattr(target, "bot", False):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Bots do not have staff profiles.",
                ephemeral=True,
            )
            return

        embed = await build_staff_profile_embed(bot, interaction.guild, target)
        await interaction.response.send_message(embed=embed, ephemeral=True)

    return staff_profile_cmd


# ----------------------------------------------------------------------
# 4. Weekly Automated Quota Digest
# ----------------------------------------------------------------------


def iso_week_key(dt: datetime | None = None) -> str:
    """Return the ISO week identifier ``YYYY-Www`` in UTC."""
    target = (dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
    iso = target.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _query_period_shift_totals_by_user(
    db: BotDatabase, guild_id: int, since_ts: float, now: float
) -> dict[int, tuple[str, float]]:
    """Return ``{user_id: (username, total_seconds_in_window)}`` including live shifts."""
    totals: dict[int, tuple[str, float]] = {}
    with db._lock:
        rows = db._conn.execute(
            """
            SELECT user_id, MAX(username) AS username,
                   COALESCE(SUM(duration_seconds), 0) AS total_seconds
            FROM staff_shifts
            WHERE guild_id = ? AND ended_at IS NOT NULL AND started_at >= ?
            GROUP BY user_id
            """,
            (int(guild_id), float(since_ts)),
        ).fetchall()
        for r in rows:
            totals[int(r["user_id"])] = (str(r["username"]), float(r["total_seconds"]))

        active_rows = db._conn.execute(
            """
            SELECT * FROM staff_shifts
            WHERE guild_id = ? AND ended_at IS NULL AND started_at >= ?
            """,
            (int(guild_id), float(since_ts)),
        ).fetchall()
        for r in active_rows:
            uid = int(r["user_id"])
            uname = str(r["username"])
            brk = float(r["break_seconds"] or 0.0)
            if r["break_started_at"] is not None:
                brk += max(0.0, now - float(r["break_started_at"]))
            elapsed = max(0.0, (now - float(r["started_at"])) - brk)
            prev_name, prev_secs = totals.get(uid, (uname, 0.0))
            totals[uid] = (prev_name or uname, prev_secs + elapsed)
    return totals


def _collect_guild_staff_roster(
    guild: discord.Guild,
    config: GuildConfig | Any | None,
    shift_totals: dict[int, tuple[str, float]],
) -> dict[int, str]:
    """Build ``{user_id: display_name}`` for all configured staff + anyone who logged shifts."""
    roster: dict[int, str] = {}
    staff_role_ids: set[int] = set()
    staff_user_ids: set[int] = set()
    if config is not None:
        staff_role_ids = (
            _extract_id_set(getattr(config, "allowed_role_ids", None))
            | _extract_id_set(getattr(config, "admin_role_ids", None))
            | _extract_id_set(getattr(config, "mod_manager_role_ids", None))
            | _extract_id_set(getattr(config, "mod_role_ids", None))
        )
        staff_user_ids = (
            _extract_id_set(getattr(config, "admin_user_ids", None))
            | _extract_id_set(getattr(config, "mod_manager_user_ids", None))
            | _extract_id_set(getattr(config, "mod_user_ids", None))
        )

    members = getattr(guild, "members", None) or []
    for m in members:
        if getattr(m, "bot", False):
            continue
        uid = getattr(m, "id", None)
        if not isinstance(uid, int) or isinstance(uid, bool):
            continue
        if uid in staff_user_ids or (staff_role_ids & _member_role_ids(m)):
            roster[uid] = (
                getattr(m, "display_name", None)
                or getattr(m, "name", None)
                or str(uid)
            )

    for uid, (uname, _) in shift_totals.items():
        if uid not in roster:
            roster[uid] = uname

    return roster


async def build_weekly_quota_digest_embed(
    bot: Any,
    guild: discord.Guild,
    config: GuildConfig | Any | None = None,
    *,
    now: float | None = None,
) -> discord.Embed:
    """Build the weekly staff quota compliance digest embed for ``guild``."""
    ts = time.time() if now is None else float(now)
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    week_key = iso_week_key(dt)
    window_start = ts - QUOTA_WINDOW_SECONDS

    cfg = config if config is not None else (
        bot.config_store.get(guild.id) if hasattr(bot, "config_store") else None
    )
    quota_minutes = (
        int(getattr(cfg, "shift_quota_minutes", DEFAULT_SHIFT_QUOTA_MINUTES))
        if cfg is not None
        else DEFAULT_SHIFT_QUOTA_MINUTES
    )
    quota_seconds = max(0, quota_minutes) * 60.0

    shift_totals = await bot.db.run(
        _query_period_shift_totals_by_user, bot.db, guild.id, window_start, ts
    )
    approved_loas: list[dict[str, Any]] = await bot.db.run(
        bot.db.list_loas, guild.id, status="approved", limit=200
    )
    excused_ids = {
        int(loa["user_id"])
        for loa in approved_loas
        if is_loa_overlapping_window(loa, window_start, ts)
    }

    roster = _collect_guild_staff_roster(guild, cfg, shift_totals)
    met: list[tuple[int, str, float]] = []
    excused: list[tuple[int, str, float]] = []
    missed: list[tuple[int, str, float]] = []

    for uid, name in roster.items():
        secs = shift_totals.get(uid, (name, 0.0))[1]
        if quota_seconds > 0 and secs >= quota_seconds:
            met.append((uid, name, secs))
        elif quota_seconds == 0 and secs > 0:
            met.append((uid, name, secs))
        elif uid in excused_ids:
            excused.append((uid, name, secs))
        else:
            missed.append((uid, name, secs))

    met.sort(key=lambda item: (-item[2], item[1].lower()))
    excused.sort(key=lambda item: (-item[2], item[1].lower()))
    missed.sort(key=lambda item: (-item[2], item[1].lower()))

    # Optional SSU hosts, ticket SLA, and staff feedback summaries (best-effort)
    top_hosts: list[dict[str, Any]] = []
    if hasattr(bot.db, "get_session_host_stats"):
        try:
            top_hosts = await bot.db.run(
                bot.db.get_session_host_stats, guild.id, since_ts=window_start, limit=5
            )
        except Exception:
            top_hosts = []

    sla_stats: dict[str, Any] = {}
    if hasattr(bot.db, "get_ticket_sla_stats"):
        try:
            sla_stats = await bot.db.run(bot.db.get_ticket_sla_stats, guild.id)
        except Exception:
            sla_stats = {}

    store = get_staff_ops_store(bot.db)
    fb_summary = await bot.db.run(
        store.get_guild_feedback_summary, guild.id, since_ts=window_start
    )

    quota_label = (
        format_duration_human(quota_seconds) if quota_seconds > 0 else "Disabled"
    )
    embed = discord.Embed(
        title=f"📊 Weekly Staff Quota Digest — {week_key}",
        description=(
            f"7-day activity summary for **{guild.name}** • Target Quota: **{quota_label}**\n"
            f"✅ Met: **{len(met)}** • 🛡️ Excused (LOA): **{len(excused)}** • ❌ Missed: **{len(missed)}**"
        ),
        colour=resolve_embed_colour(cfg, APP_PENDING_COLOUR),
        timestamp=dt,
    )

    met_lines = [
        f"• <@{uid}> — **{format_duration_human(secs)}**" for uid, _, secs in met
    ]
    excused_lines = [
        f"• <@{uid}> — {format_duration_human(secs)} *(Approved LOA)*"
        for uid, _, secs in excused
    ]
    missed_lines = [
        f"• <@{uid}> — {format_duration_human(secs)}" for uid, _, secs in missed
    ]

    embed.add_field(
        name=f"✅ Met Quota ({len(met)})",
        value=_format_joined_lines(met_lines) if met_lines else "None",
        inline=False,
    )
    embed.add_field(
        name=f"🛡️ Excused — Approved LOA ({len(excused)})",
        value=_format_joined_lines(excused_lines) if excused_lines else "None",
        inline=False,
    )
    embed.add_field(
        name=f"❌ Missed Quota ({len(missed)})",
        value=_format_joined_lines(missed_lines) if missed_lines else "None",
        inline=False,
    )

    if top_hosts:
        host_lines = [
            f"{idx}. <@{h['host_id']}> — **{h['hosted_count']}** SSU{'s' if h['hosted_count'] != 1 else ''}"
            for idx, h in enumerate(top_hosts, start=1)
        ]
        embed.add_field(
            name="🎮 Top SSU Hosts (7d)",
            value=_format_joined_lines(host_lines),
            inline=True,
        )

    ops_lines: list[str] = []
    if sla_stats and int(sla_stats.get("total") or 0) > 0:
        avg_resp = (
            format_duration_human(sla_stats["avg_first_response"])
            if sla_stats.get("avg_first_response") is not None
            else "N/A"
        )
        avg_dur = (
            format_duration_human(sla_stats["avg_duration"])
            if sla_stats.get("avg_duration") is not None
            else "N/A"
        )
        ops_lines.append(
            f"Tickets Archived: **{sla_stats['total']}** (Resp: {avg_resp} • Dur: {avg_dur})"
        )
    if fb_summary.get("count", 0) > 0 and fb_summary.get("avg_rating") is not None:
        ops_lines.append(
            f"Staff Feedback (7d): **{fb_summary['avg_rating']:.2f} ⭐** ({fb_summary['count']} reviews)"
        )
    if getattr(bot, "db", None) is not None and hasattr(bot.db, "_conn"):
        try:
            from erlc_bot.moderation import format_response_seconds, get_moderation_store

            mc_guild = await bot.db.run(
                get_moderation_store(bot.db).get_guild_modcall_stats,
                guild.id,
                since_ts=window_start,
            )
            if mc_guild["total"] > 0:
                ops_lines.append(
                    f"Mod Calls (7d): **{mc_guild['resolved']}/{mc_guild['total']}** resolved "
                    f"(Avg Resp: {format_response_seconds(mc_guild['avg_response_seconds'])})"
                )
        except Exception:
            pass
    if ops_lines:
        embed.add_field(
            name="📈 Tickets & Feedback",
            value="\n".join(ops_lines)[:1024],
            inline=True,
        )

    embed.set_footer(
        text=f"{guild.name} • Weekly Quota Digest • {week_key}",
        icon_url=_resolve_guild_icon_url(guild),
    )
    return embed


def _resolve_quota_digest_channel(
    bot: Any, guild: discord.Guild, config: GuildConfig | Any | None
) -> Any | None:
    if config is not None:
        for attr in ("quota_digest_channel_id", "staff_shifts_channel_id"):
            cid = _parse_int_id(getattr(config, attr, None))
            if cid is not None:
                ch = resolve_text_channel(guild, cid, bot=bot)
                if ch is not None:
                    return ch
    return resolve_log_channel(bot, guild, config)


async def run_manual_quota_digest(
    bot: Any,
    guild: discord.Guild,
    *,
    channel: discord.abc.Messageable | None = None,
    now: float | None = None,
    record_run: bool = False,
) -> tuple[discord.Embed, discord.Message | None]:
    """Generate (and optionally send) a weekly quota digest on demand."""
    ts = time.time() if now is None else float(now)
    cfg = bot.config_store.get(guild.id) if hasattr(bot, "config_store") else None
    embed = await build_weekly_quota_digest_embed(bot, guild, cfg, now=ts)

    target_channel: Any = channel
    if target_channel is None and record_run:
        target_channel = _resolve_quota_digest_channel(bot, guild, cfg)

    sent_msg: discord.Message | None = None
    if target_channel is not None and hasattr(target_channel, "send"):
        sent_msg = await target_channel.send(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        if record_run:
            store = get_staff_ops_store(bot.db)
            wk = iso_week_key(datetime.fromtimestamp(ts, tz=timezone.utc))
            await bot.db.run(store.record_quota_digest_run, guild.id, wk, sent_at=ts)

    return embed, sent_msg


async def run_weekly_quota_digest_tick(
    bot: Any, *, now_dt: datetime | None = None
) -> list[int]:
    """Periodic tick that dispatches each guild's weekly quota digest once per ISO week.

    Returns the list of guild IDs that had a digest posted during this tick.
    """
    dt = (now_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
    ts = dt.timestamp()
    week_key = iso_week_key(dt)
    store = get_staff_ops_store(bot.db)
    sent_guilds: list[int] = []

    for guild in list(getattr(bot, "guilds", []) or []):
        cfg = bot.config_store.get(guild.id) if hasattr(bot, "config_store") else None
        if cfg is None or not bool(getattr(cfg, "quota_digest_enabled", False)):
            continue

        try:
            target_weekday = int(getattr(cfg, "quota_digest_weekday", 6))
        except (TypeError, ValueError):
            target_weekday = 6
        try:
            target_hour = int(getattr(cfg, "quota_digest_hour_utc", 18))
        except (TypeError, ValueError):
            target_hour = 18

        target_weekday = max(0, min(6, target_weekday))
        target_hour = max(0, min(23, target_hour))

        if (dt.weekday(), dt.hour) < (target_weekday, target_hour):
            continue

        already_sent = await bot.db.run(store.has_quota_digest_run, guild.id, week_key)
        if already_sent:
            continue

        channel = _resolve_quota_digest_channel(bot, guild, cfg)
        if channel is None:
            continue

        embed = await build_weekly_quota_digest_embed(bot, guild, cfg, now=ts)
        try:
            await channel.send(
                embed=embed,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException as exc:
            logger.warning(
                "Failed to send weekly quota digest for guild %s: %s",
                guild.id,
                exc,
            )
            continue

        await bot.db.run(store.record_quota_digest_run, guild.id, week_key, sent_at=ts)
        sent_guilds.append(guild.id)

    return sent_guilds


def attach_shift_digest_command(
    shift_group: app_commands.Group, bot: ErlcBot
) -> app_commands.Command[Any, ..., Any]:
    """Attach `/shift digest [post_to_channel]` onto the existing `/shift` command group."""
    existing = shift_group.get_command("digest")
    if existing is not None:
        return existing  # type: ignore[return-value]

    @shift_group.command(
        name="digest",
        description="Preview or post the weekly staff quota compliance digest (Mod Managers only)",
    )
    @app_commands.describe(
        post_to_channel="Optional channel to publish the digest to (omit for an ephemeral preview)"
    )
    async def shift_digest_cmd(
        interaction: discord.Interaction,
        post_to_channel: discord.TextChannel | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "This command can only be used inside a server.",
                ephemeral=True,
            )
            return

        config = bot.config_store.get(interaction.guild.id)
        if not is_staff_mod_manager(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only Mod Managers or server administrators can run the quota digest.",
                ephemeral=True,
            )
            return

        embed, sent = await run_manual_quota_digest(
            bot,
            interaction.guild,
            channel=post_to_channel,
            record_run=False,
        )
        if post_to_channel is not None and sent is not None:
            await interaction.response.send_message(
                f"{em('checkmark', '✅')} Published weekly quota digest to {post_to_channel.mention}.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(embed=embed, ephemeral=True)

    return shift_digest_cmd
