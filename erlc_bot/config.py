from __future__ import annotations

import asyncio
import errno
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import discord

from erlc_bot.utils import is_bot_owner

try:
    from cryptography.fernet import Fernet, InvalidToken
except ImportError:  # pragma: no cover - optional fallback if cryptography is absent
    Fernet = None  # type: ignore[assignment,misc]
    InvalidToken = Exception  # type: ignore[assignment,misc]

if TYPE_CHECKING:
    from erlc_bot.database import BotDatabase

logger = logging.getLogger(__name__)

ENCRYPTED_PREFIX = "enc:v1:"
DEFAULT_VOTE_THRESHOLD = 15
GUILD_SOFT_DELETE_GRACE_SECONDS = 7 * 24 * 60 * 60  # 7 days
VALID_ERLC_LOG_FEEDS = ("joinlogs", "killlogs", "commandlogs", "modcalls")
ALL_SETUP_FEATURES: tuple[str, ...] = (
    "erlc",
    "erlc_automation",
    "sessions",
    "tickets",
    "music",
    "staff_management",
    "feedback",
    "mod_scenes",
    "autoroles",
    "welcome",
    "stats_channels",
    "branding",
)
DEFAULT_AUTO_JOIN_PM_MESSAGE = (
    "Thank you for joining {server}! We're excited to have you here. "
    "Be sure to check out our community to learn more about upcoming roleplays "
    "and activities. Our community code is {code}"
)
DEFAULT_AUTO_HINT_MESSAGES: tuple[str, ...] = (
    ":m Welcome to {server}! Please read our rules and keep roleplay realistic at all times.",
    ":h Need help or witnessing a rulebreaker? Type !mod in-game to alert online staff.",
    ":h Enjoying {server}? Invite friends with join code {code} and check Discord for upcoming SSUs!",
    ":m Reminder: Respect all players and staff. RDM, VDM, and Fail Roleplay are strictly prohibited.",
)
DEFAULT_STATUS_FOOTER = (
    "Make sure to read through our Game Rules before joining any session. "
    "Sessions are hosted when staff are available, so do not ping staff to request one."
)
DEFAULT_EMBED_ACCENT_HEX = "#281F1A"
DEFAULT_EMBED_ACCENT_COLOUR = discord.Colour.from_rgb(40, 31, 26)
_HEX_COLOR_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")


def normalize_hex_color(value: object) -> str | None:
    """Normalize a 6-digit hex color string to ``#RRGGBB``, or return ``None``."""
    if not isinstance(value, str):
        return None
    match = _HEX_COLOR_RE.fullmatch(value.strip())
    if not match:
        return None
    return f"#{match.group(1).upper()}"


def resolve_embed_colour(
    config: GuildConfig | None,
    fallback: discord.Colour | None = None,
) -> discord.Colour:
    """Return the guild's custom embed accent colour if configured, else ``fallback``."""
    if config is not None:
        normalized = normalize_hex_color(getattr(config, "embed_accent_color", None))
        if normalized is not None:
            return discord.Colour(int(normalized[1:], 16))
    return fallback if fallback is not None else DEFAULT_EMBED_ACCENT_COLOUR


def guild_embed_colour(
    bot: Any,
    guild_id: int | None,
    fallback: discord.Colour | None = None,
) -> discord.Colour:
    """Look up a guild's configured embed accent colour from ``bot.config_store``."""
    config: GuildConfig | None = None
    if bot is not None and guild_id is not None:
        store = getattr(bot, "config_store", None)
        if store is not None and hasattr(store, "get"):
            config = store.get(guild_id)
    return resolve_embed_colour(config, fallback)


def get_global_erlc_authorization() -> str:
    """Return the bot-wide ER:LC PRC Authorization key from ``ERLC_GLOBAL_AUTHORIZATION``."""
    return os.getenv("ERLC_GLOBAL_AUTHORIZATION", "").strip()


def _as_int_list(value: object) -> list[int]:
    if not isinstance(value, list):
        return []
    result: list[int] = []
    for item in value:
        if isinstance(item, int) and not isinstance(item, bool):
            result.append(item)
    return result


def _as_str_list(value: object, *, allowed: tuple[str, ...] | None = None) -> list[str]:
    if not isinstance(value, list):
        return []
    allowed_set = set(allowed) if allowed is not None else None
    result: list[str] = []
    for item in value:
        if isinstance(item, str):
            cleaned = item.strip()
            if cleaned and (allowed_set is None or cleaned in allowed_set):
                if cleaned not in result:
                    result.append(cleaned)
    return result


def _as_optional_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _as_optional_float(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _as_optional_str(value: object) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return None


def _as_bool(value: object, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    return default


def _as_reaction_role_mappings(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        emoji = _as_optional_str(item.get("emoji"))
        role_id = _as_optional_int(item.get("role_id"))
        if not emoji or role_id is None or role_id <= 0:
            continue
        raw_label = item.get("label")
        label = raw_label.strip() if isinstance(raw_label, str) else ""
        result.append(
            {
                "emoji": emoji,
                "role_id": role_id,
                "label": label,
            }
        )
    return result


def _as_ticket_categories(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for item in value:
        if not isinstance(item, dict):
            continue
        raw_key = _as_optional_str(item.get("key"))
        label = _as_optional_str(item.get("label"))
        if not raw_key or not label:
            continue
        key = raw_key.lower()
        if key in seen_keys:
            continue
        seen_keys.add(key)
        short_slug = _as_optional_str(item.get("short_slug")) or key[:16]
        emoji = _as_optional_str(item.get("emoji")) or "🎫"
        raw_desc = item.get("description")
        description = raw_desc.strip() if isinstance(raw_desc, str) else ""
        raw_sel_desc = item.get("select_description")
        select_description = raw_sel_desc.strip() if isinstance(raw_sel_desc, str) else ""
        role_ids = _as_int_list(item.get("role_ids"))
        category_id = _as_optional_int(item.get("category_id"))
        entry: dict[str, Any] = {
            "key": key,
            "short_slug": short_slug,
            "label": label,
            "emoji": emoji,
            "description": description,
            "select_description": select_description,
            "role_ids": role_ids,
        }
        if category_id is not None:
            entry["category_id"] = category_id
        result.append(entry)
    return result


class SecretCipher:
    """Optional Fernet encryption wrapper for sensitive ER:LC keys stored on disk."""

    def __init__(self, key: str | None = None) -> None:
        raw_key = (key if key is not None else os.getenv("CONFIG_ENCRYPTION_KEY", "")).strip()
        self._fernet: Any = None
        if raw_key:
            if Fernet is None:
                raise RuntimeError(
                    "CONFIG_ENCRYPTION_KEY is set, but 'cryptography' is not installed."
                )
            self._fernet = Fernet(raw_key.encode("utf-8"))

    @property
    def enabled(self) -> bool:
        return self._fernet is not None

    def encrypt(self, plaintext: str) -> str:
        if not plaintext or not self._fernet:
            return plaintext
        if plaintext.startswith(ENCRYPTED_PREFIX):
            return plaintext
        token = self._fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")
        return f"{ENCRYPTED_PREFIX}{token}"

    def decrypt(self, value: str) -> str:
        if not value or not value.startswith(ENCRYPTED_PREFIX):
            return value
        if not self._fernet:
            logger.error(
                "Encrypted credentials found in config storage, but CONFIG_ENCRYPTION_KEY is not set."
            )
            return ""
        token = value[len(ENCRYPTED_PREFIX) :].encode("utf-8")
        try:
            return self._fernet.decrypt(token).decode("utf-8")
        except InvalidToken:
            logger.error("Failed to decrypt credential with CONFIG_ENCRYPTION_KEY.")
            return ""


@dataclass
class GuildConfig:
    allowed_role_ids: list[int] = field(default_factory=list)
    enabled_features: list[str] = field(default_factory=list)
    mod_role_ids: list[int] = field(default_factory=list)
    mod_user_ids: list[int] = field(default_factory=list)
    admin_role_ids: list[int] = field(default_factory=list)
    admin_user_ids: list[int] = field(default_factory=list)
    mod_manager_role_ids: list[int] = field(default_factory=list)
    mod_manager_user_ids: list[int] = field(default_factory=list)
    server_key: str = ""
    authorization: str = ""
    status_channel_id: int | None = None
    log_channel_id: int | None = None
    status_message_id: int | None = None
    session_message_id: int | None = None
    session_channel_id: int | None = None
    session_server_name: str | None = None
    session_join_key: str | None = None
    session_state: str | None = None
    session_opened_by_id: int | None = None
    session_cohost_id: int | None = None
    vote_threshold: int = DEFAULT_VOTE_THRESHOLD
    vote_voters: list[int] = field(default_factory=list)
    ping_role_ids: list[int] = field(default_factory=list)
    command_channel_ids: list[int] = field(default_factory=list)
    status_banner_url: str | None = None
    vote_banner_url: str | None = None
    session_banner_url: str | None = None
    shutdown_banner_url: str | None = None
    reminder_banner_url: str | None = None
    schedule_text: str | None = None
    status_footer_text: str | None = None
    server_name: str | None = None
    game_icon_url: str | None = None
    feedback_channel_id: int | None = None
    feedback_panel_channel_id: int | None = None
    feedback_panel_message_id: int | None = None
    ticket_panel_channel_id: int | None = None
    ticket_panel_message_id: int | None = None
    ticket_category_id: int | None = None
    ticket_general_category_id: int | None = None
    ticket_ia_category_id: int | None = None
    ticket_executive_category_id: int | None = None
    ticket_banner_url: str | None = None
    ticket_logo_url: str | None = None
    ticket_general_role_ids: list[int] = field(default_factory=list)
    ticket_ia_role_ids: list[int] = field(default_factory=list)
    ticket_executive_role_ids: list[int] = field(default_factory=list)
    ticket_categories: list[dict[str, Any]] = field(default_factory=list)
    ticket_per_category_limit: bool = False
    ticket_require_modal: bool = True
    mod_scene_lobby_vc_id: int | None = None
    active_mod_scene_vc_ids: list[int] = field(default_factory=list)
    bot_nickname: str | None = None
    bot_avatar_url: str | None = None
    embed_accent_color: str | None = None
    dj_role_ids: list[int] = field(default_factory=list)
    erlc_log_channel_id: int | None = None
    erlc_log_feeds: list[str] = field(default_factory=list)
    join_role_ids: list[int] = field(default_factory=list)
    reaction_role_channel_id: int | None = None
    reaction_role_message_id: int | None = None
    reaction_role_title: str | None = None
    reaction_role_description: str | None = None
    reaction_role_mappings: list[dict[str, Any]] = field(default_factory=list)
    welcome_channel_id: int | None = None
    welcome_message: str | None = None
    member_count_channel_id: int | None = None
    member_count_format: str | None = None
    join_code_channel_id: int | None = None
    join_code_format: str | None = None
    staff_promotions_channel_id: int | None = None
    staff_infractions_channel_id: int | None = None
    staff_shifts_channel_id: int | None = None
    shift_quota_minutes: int = 240
    ticket_auto_close_hours: int | None = None
    # v5 ER:LC automation
    auto_join_pm_enabled: bool = False
    auto_join_pm_message: str | None = None
    auto_hint_enabled: bool = False
    auto_hint_interval_minutes: int = 15
    auto_hint_messages: list[str] = field(default_factory=list)
    auto_hint_mode: str = "hint"
    staff_ratio_alert_enabled: bool = False
    staff_ratio_min_players: int = 10
    staff_ratio_min_staff: int = 2
    staff_ratio_alert_channel_id: int | None = None
    staff_ratio_alert_role_id: int | None = None
    staff_ratio_cooldown_minutes: int = 30
    # v5 Staff operations
    quota_digest_enabled: bool = False
    quota_digest_channel_id: int | None = None
    quota_digest_weekday: int = 6
    quota_digest_hour_utc: int = 18
    infraction_escalation_threshold: int = 0
    infraction_escalation_channel_id: int | None = None
    # v5 Tickets & community
    ticket_ratings_enabled: bool = True
    suggestions_channel_id: int | None = None
    # v6 Moderation, Ban Appeals & Public Server Directory
    mod_case_alert_channel_id: int | None = None
    ban_appeals_enabled: bool = False
    ban_appeal_channel_id: int | None = None
    ban_appeal_ping_role_ids: list[int] = field(default_factory=list)
    ban_appeal_intro: str | None = None
    ban_appeal_questions: list[str] = field(default_factory=list)
    ban_appeal_auto_unban: bool = True
    public_directory_enabled: bool = False
    public_slug: str | None = None
    public_tagline: str | None = None
    public_description: str | None = None
    public_invite_url: str | None = None
    public_tags: list[str] = field(default_factory=list)
    public_show_join_code: bool = True
    public_show_applications: bool = True
    public_show_appeals: bool = True
    removed_at: float | None = None

    @classmethod
    def from_dict(
        cls, data: dict[str, Any], cipher: SecretCipher | None = None
    ) -> GuildConfig:
        threshold = _as_optional_int(data.get("vote_threshold"))
        if threshold is None or threshold < 1:
            threshold = DEFAULT_VOTE_THRESHOLD

        raw_server_key = str(data.get("server_key") or "")
        raw_authorization = str(data.get("authorization") or "")
        if cipher is not None:
            raw_server_key = cipher.decrypt(raw_server_key)
            raw_authorization = cipher.decrypt(raw_authorization)

        # Legacy field ``shift_log_channel_id`` is intentionally ignored on load.
        return cls(
            allowed_role_ids=_as_int_list(data.get("allowed_role_ids")),
            enabled_features=_as_str_list(
                data.get("enabled_features"), allowed=ALL_SETUP_FEATURES
            ),
            mod_role_ids=_as_int_list(data.get("mod_role_ids")),
            mod_user_ids=_as_int_list(data.get("mod_user_ids")),
            admin_role_ids=_as_int_list(data.get("admin_role_ids")),
            admin_user_ids=_as_int_list(data.get("admin_user_ids")),
            mod_manager_role_ids=_as_int_list(data.get("mod_manager_role_ids")),
            mod_manager_user_ids=_as_int_list(data.get("mod_manager_user_ids")),
            server_key=raw_server_key,
            authorization=raw_authorization,
            status_channel_id=_as_optional_int(data.get("status_channel_id")),
            log_channel_id=_as_optional_int(data.get("log_channel_id")),
            status_message_id=_as_optional_int(data.get("status_message_id")),
            session_message_id=_as_optional_int(data.get("session_message_id")),
            session_channel_id=_as_optional_int(data.get("session_channel_id")),
            session_server_name=_as_optional_str(data.get("session_server_name")),
            session_join_key=_as_optional_str(data.get("session_join_key")),
            session_state=_as_optional_str(data.get("session_state")),
            session_opened_by_id=_as_optional_int(data.get("session_opened_by_id")),
            session_cohost_id=_as_optional_int(data.get("session_cohost_id")),
            vote_threshold=threshold,
            vote_voters=_as_int_list(data.get("vote_voters")),
            ping_role_ids=_as_int_list(data.get("ping_role_ids")),
            command_channel_ids=_as_int_list(data.get("command_channel_ids")),
            status_banner_url=_as_optional_str(data.get("status_banner_url")),
            vote_banner_url=_as_optional_str(data.get("vote_banner_url")),
            session_banner_url=_as_optional_str(data.get("session_banner_url")),
            shutdown_banner_url=_as_optional_str(data.get("shutdown_banner_url")),
            reminder_banner_url=_as_optional_str(data.get("reminder_banner_url")),
            schedule_text=_as_optional_str(data.get("schedule_text")),
            status_footer_text=_as_optional_str(data.get("status_footer_text")),
            server_name=_as_optional_str(data.get("server_name")),
            game_icon_url=_as_optional_str(data.get("game_icon_url")),
            feedback_channel_id=_as_optional_int(data.get("feedback_channel_id")),
            feedback_panel_channel_id=_as_optional_int(
                data.get("feedback_panel_channel_id")
            ),
            feedback_panel_message_id=_as_optional_int(
                data.get("feedback_panel_message_id")
            ),
            ticket_panel_channel_id=_as_optional_int(
                data.get("ticket_panel_channel_id")
            ),
            ticket_panel_message_id=_as_optional_int(
                data.get("ticket_panel_message_id")
            ),
            ticket_category_id=_as_optional_int(data.get("ticket_category_id")),
            ticket_general_category_id=_as_optional_int(
                data.get("ticket_general_category_id")
            ),
            ticket_ia_category_id=_as_optional_int(data.get("ticket_ia_category_id")),
            ticket_executive_category_id=_as_optional_int(
                data.get("ticket_executive_category_id")
            ),
            ticket_banner_url=_as_optional_str(data.get("ticket_banner_url")),
            ticket_logo_url=_as_optional_str(data.get("ticket_logo_url")),
            ticket_general_role_ids=_as_int_list(data.get("ticket_general_role_ids")),
            ticket_ia_role_ids=_as_int_list(data.get("ticket_ia_role_ids")),
            ticket_executive_role_ids=_as_int_list(data.get("ticket_executive_role_ids")),
            ticket_categories=_as_ticket_categories(data.get("ticket_categories")),
            ticket_per_category_limit=_as_bool(data.get("ticket_per_category_limit"), False),
            ticket_require_modal=_as_bool(data.get("ticket_require_modal"), True),
            mod_scene_lobby_vc_id=_as_optional_int(data.get("mod_scene_lobby_vc_id")),
            active_mod_scene_vc_ids=_as_int_list(data.get("active_mod_scene_vc_ids")),
            bot_nickname=_as_optional_str(data.get("bot_nickname")),
            bot_avatar_url=_as_optional_str(data.get("bot_avatar_url")),
            embed_accent_color=normalize_hex_color(data.get("embed_accent_color")),
            dj_role_ids=_as_int_list(data.get("dj_role_ids")),
            erlc_log_channel_id=_as_optional_int(data.get("erlc_log_channel_id")),
            erlc_log_feeds=_as_str_list(
                data.get("erlc_log_feeds"), allowed=VALID_ERLC_LOG_FEEDS
            ),
            join_role_ids=_as_int_list(data.get("join_role_ids")),
            reaction_role_channel_id=_as_optional_int(data.get("reaction_role_channel_id")),
            reaction_role_message_id=_as_optional_int(data.get("reaction_role_message_id")),
            reaction_role_title=_as_optional_str(data.get("reaction_role_title")),
            reaction_role_description=_as_optional_str(data.get("reaction_role_description")),
            reaction_role_mappings=_as_reaction_role_mappings(
                data.get("reaction_role_mappings")
            ),
            welcome_channel_id=_as_optional_int(data.get("welcome_channel_id")),
            welcome_message=_as_optional_str(data.get("welcome_message")),
            member_count_channel_id=_as_optional_int(data.get("member_count_channel_id")),
            member_count_format=_as_optional_str(data.get("member_count_format")),
            join_code_channel_id=_as_optional_int(data.get("join_code_channel_id")),
            join_code_format=_as_optional_str(data.get("join_code_format")),
            staff_promotions_channel_id=_as_optional_int(
                data.get("staff_promotions_channel_id")
            ),
            staff_infractions_channel_id=_as_optional_int(
                data.get("staff_infractions_channel_id")
            ),
            staff_shifts_channel_id=_as_optional_int(
                data.get("staff_shifts_channel_id")
            ),
            shift_quota_minutes=(
                max(0, raw_quota)
                if (raw_quota := _as_optional_int(data.get("shift_quota_minutes"))) is not None
                else 240
            ),
            ticket_auto_close_hours=(
                raw_ac
                if (raw_ac := _as_optional_int(data.get("ticket_auto_close_hours"))) is not None
                and raw_ac >= 1
                else None
            ),
            auto_join_pm_enabled=_as_bool(data.get("auto_join_pm_enabled"), False),
            auto_join_pm_message=_as_optional_str(data.get("auto_join_pm_message")),
            auto_hint_enabled=_as_bool(data.get("auto_hint_enabled"), False),
            auto_hint_interval_minutes=(
                max(1, raw_ahi)
                if (raw_ahi := _as_optional_int(data.get("auto_hint_interval_minutes"))) is not None
                else 15
            ),
            auto_hint_messages=_as_str_list(data.get("auto_hint_messages")),
            auto_hint_mode=(
                raw_ahm
                if (raw_ahm := _as_optional_str(data.get("auto_hint_mode"))) in {"hint", "message"}
                else "hint"
            ),
            staff_ratio_alert_enabled=_as_bool(
                data.get("staff_ratio_alert_enabled"), False
            ),
            staff_ratio_min_players=(
                max(1, raw_smp)
                if (raw_smp := _as_optional_int(data.get("staff_ratio_min_players"))) is not None
                else 10
            ),
            staff_ratio_min_staff=(
                max(1, raw_sms)
                if (raw_sms := _as_optional_int(data.get("staff_ratio_min_staff"))) is not None
                else 2
            ),
            staff_ratio_alert_channel_id=_as_optional_int(
                data.get("staff_ratio_alert_channel_id")
            ),
            staff_ratio_alert_role_id=_as_optional_int(
                data.get("staff_ratio_alert_role_id")
            ),
            staff_ratio_cooldown_minutes=(
                max(1, raw_scd)
                if (raw_scd := _as_optional_int(data.get("staff_ratio_cooldown_minutes")))
                is not None
                else 30
            ),
            quota_digest_enabled=_as_bool(data.get("quota_digest_enabled"), False),
            quota_digest_channel_id=_as_optional_int(
                data.get("quota_digest_channel_id")
            ),
            quota_digest_weekday=(
                raw_qdw
                if (raw_qdw := _as_optional_int(data.get("quota_digest_weekday"))) is not None
                and 0 <= raw_qdw <= 6
                else 6
            ),
            quota_digest_hour_utc=(
                raw_qdh
                if (raw_qdh := _as_optional_int(data.get("quota_digest_hour_utc"))) is not None
                and 0 <= raw_qdh <= 23
                else 18
            ),
            infraction_escalation_threshold=(
                max(0, raw_iet)
                if (raw_iet := _as_optional_int(data.get("infraction_escalation_threshold")))
                is not None
                else 0
            ),
            infraction_escalation_channel_id=_as_optional_int(
                data.get("infraction_escalation_channel_id")
            ),
            ticket_ratings_enabled=_as_bool(data.get("ticket_ratings_enabled"), True),
            suggestions_channel_id=_as_optional_int(
                data.get("suggestions_channel_id")
            ),
            mod_case_alert_channel_id=_as_optional_int(
                data.get("mod_case_alert_channel_id")
            ),
            ban_appeals_enabled=_as_bool(data.get("ban_appeals_enabled"), False),
            ban_appeal_channel_id=_as_optional_int(
                data.get("ban_appeal_channel_id")
            ),
            ban_appeal_ping_role_ids=_as_int_list(
                data.get("ban_appeal_ping_role_ids")
            ),
            ban_appeal_intro=_as_optional_str(data.get("ban_appeal_intro")),
            ban_appeal_questions=_as_str_list(data.get("ban_appeal_questions")),
            ban_appeal_auto_unban=_as_bool(data.get("ban_appeal_auto_unban"), True),
            public_directory_enabled=_as_bool(
                data.get("public_directory_enabled"), False
            ),
            public_slug=_as_optional_str(data.get("public_slug")),
            public_tagline=_as_optional_str(data.get("public_tagline")),
            public_description=_as_optional_str(data.get("public_description")),
            public_invite_url=_as_optional_str(data.get("public_invite_url")),
            public_tags=_as_str_list(data.get("public_tags")),
            public_show_join_code=_as_bool(data.get("public_show_join_code"), True),
            public_show_applications=_as_bool(
                data.get("public_show_applications"), True
            ),
            public_show_appeals=_as_bool(data.get("public_show_appeals"), True),
            removed_at=_as_optional_float(data.get("removed_at")),
        )

    def to_dict(self, cipher: SecretCipher | None = None) -> dict[str, Any]:
        stored_server_key = (
            cipher.encrypt(self.server_key) if cipher is not None else self.server_key
        )
        stored_authorization = (
            cipher.encrypt(self.authorization)
            if cipher is not None
            else self.authorization
        )
        payload: dict[str, Any] = {
            "allowed_role_ids": self.allowed_role_ids,
            "server_key": stored_server_key,
            "authorization": stored_authorization,
        }
        optional_fields: dict[str, Any] = {
            "status_channel_id": self.status_channel_id,
            "log_channel_id": self.log_channel_id,
            "status_message_id": self.status_message_id,
            "session_message_id": self.session_message_id,
            "session_channel_id": self.session_channel_id,
            "session_server_name": self.session_server_name,
            "session_join_key": self.session_join_key,
            "session_state": self.session_state,
            "session_opened_by_id": self.session_opened_by_id,
            "session_cohost_id": self.session_cohost_id,
            "server_name": self.server_name,
            "status_banner_url": self.status_banner_url,
            "vote_banner_url": self.vote_banner_url,
            "session_banner_url": self.session_banner_url,
            "shutdown_banner_url": self.shutdown_banner_url,
            "reminder_banner_url": self.reminder_banner_url,
            "schedule_text": self.schedule_text,
            "status_footer_text": self.status_footer_text,
            "game_icon_url": self.game_icon_url,
            "feedback_channel_id": self.feedback_channel_id,
            "feedback_panel_channel_id": self.feedback_panel_channel_id,
            "feedback_panel_message_id": self.feedback_panel_message_id,
            "ticket_panel_channel_id": self.ticket_panel_channel_id,
            "ticket_panel_message_id": self.ticket_panel_message_id,
            "ticket_category_id": self.ticket_category_id,
            "ticket_general_category_id": self.ticket_general_category_id,
            "ticket_ia_category_id": self.ticket_ia_category_id,
            "ticket_executive_category_id": self.ticket_executive_category_id,
            "ticket_banner_url": self.ticket_banner_url,
            "ticket_logo_url": self.ticket_logo_url,
            "mod_scene_lobby_vc_id": self.mod_scene_lobby_vc_id,
            "bot_nickname": self.bot_nickname,
            "bot_avatar_url": self.bot_avatar_url,
            "embed_accent_color": normalize_hex_color(self.embed_accent_color),
            "erlc_log_channel_id": self.erlc_log_channel_id,
            "reaction_role_channel_id": self.reaction_role_channel_id,
            "reaction_role_message_id": self.reaction_role_message_id,
            "reaction_role_title": self.reaction_role_title,
            "reaction_role_description": self.reaction_role_description,
            "welcome_channel_id": self.welcome_channel_id,
            "welcome_message": self.welcome_message,
            "member_count_channel_id": self.member_count_channel_id,
            "member_count_format": self.member_count_format,
            "join_code_channel_id": self.join_code_channel_id,
            "join_code_format": self.join_code_format,
            "staff_promotions_channel_id": self.staff_promotions_channel_id,
            "staff_infractions_channel_id": self.staff_infractions_channel_id,
            "staff_shifts_channel_id": self.staff_shifts_channel_id,
            "ticket_auto_close_hours": self.ticket_auto_close_hours,
            "auto_join_pm_message": self.auto_join_pm_message,
            "staff_ratio_alert_channel_id": self.staff_ratio_alert_channel_id,
            "staff_ratio_alert_role_id": self.staff_ratio_alert_role_id,
            "quota_digest_channel_id": self.quota_digest_channel_id,
            "infraction_escalation_channel_id": self.infraction_escalation_channel_id,
            "suggestions_channel_id": self.suggestions_channel_id,
            "mod_case_alert_channel_id": self.mod_case_alert_channel_id,
            "ban_appeal_channel_id": self.ban_appeal_channel_id,
            "ban_appeal_intro": self.ban_appeal_intro,
            "public_slug": self.public_slug,
            "public_tagline": self.public_tagline,
            "public_description": self.public_description,
            "public_invite_url": self.public_invite_url,
            "removed_at": self.removed_at,
        }
        for key, value in optional_fields.items():
            if value is not None:
                payload[key] = value
        if self.ban_appeals_enabled:
            payload["ban_appeals_enabled"] = True
        if self.ban_appeal_ping_role_ids:
            payload["ban_appeal_ping_role_ids"] = self.ban_appeal_ping_role_ids
        if self.ban_appeal_questions:
            cleaned_q = _as_str_list(self.ban_appeal_questions)
            if cleaned_q:
                payload["ban_appeal_questions"] = cleaned_q
        if not self.ban_appeal_auto_unban:
            payload["ban_appeal_auto_unban"] = False
        if self.public_directory_enabled:
            payload["public_directory_enabled"] = True
        if self.public_tags:
            cleaned_tags = _as_str_list(self.public_tags)
            if cleaned_tags:
                payload["public_tags"] = cleaned_tags
        if not self.public_show_join_code:
            payload["public_show_join_code"] = False
        if not self.public_show_applications:
            payload["public_show_applications"] = False
        if not self.public_show_appeals:
            payload["public_show_appeals"] = False
        if self.shift_quota_minutes != 240:
            payload["shift_quota_minutes"] = self.shift_quota_minutes
        if self.auto_join_pm_enabled:
            payload["auto_join_pm_enabled"] = True
        if self.auto_hint_enabled:
            payload["auto_hint_enabled"] = True
        if self.auto_hint_interval_minutes != 15:
            payload["auto_hint_interval_minutes"] = self.auto_hint_interval_minutes
        if self.auto_hint_messages:
            cleaned_hints = _as_str_list(self.auto_hint_messages)
            if cleaned_hints:
                payload["auto_hint_messages"] = cleaned_hints
        if self.auto_hint_mode in {"hint", "message"} and self.auto_hint_mode != "hint":
            payload["auto_hint_mode"] = self.auto_hint_mode
        if self.staff_ratio_alert_enabled:
            payload["staff_ratio_alert_enabled"] = True
        if self.staff_ratio_min_players != 10:
            payload["staff_ratio_min_players"] = self.staff_ratio_min_players
        if self.staff_ratio_min_staff != 2:
            payload["staff_ratio_min_staff"] = self.staff_ratio_min_staff
        if self.staff_ratio_cooldown_minutes != 30:
            payload["staff_ratio_cooldown_minutes"] = self.staff_ratio_cooldown_minutes
        if self.quota_digest_enabled:
            payload["quota_digest_enabled"] = True
        if self.quota_digest_weekday != 6:
            payload["quota_digest_weekday"] = self.quota_digest_weekday
        if self.quota_digest_hour_utc != 18:
            payload["quota_digest_hour_utc"] = self.quota_digest_hour_utc
        if self.infraction_escalation_threshold > 0:
            payload["infraction_escalation_threshold"] = (
                self.infraction_escalation_threshold
            )
        if not self.ticket_ratings_enabled:
            payload["ticket_ratings_enabled"] = False

        if self.enabled_features:
            payload["enabled_features"] = _as_str_list(
                self.enabled_features, allowed=ALL_SETUP_FEATURES
            )
        if self.mod_role_ids:
            payload["mod_role_ids"] = self.mod_role_ids
        if self.mod_user_ids:
            payload["mod_user_ids"] = self.mod_user_ids
        if self.admin_role_ids:
            payload["admin_role_ids"] = self.admin_role_ids
        if self.admin_user_ids:
            payload["admin_user_ids"] = self.admin_user_ids
        if self.mod_manager_role_ids:
            payload["mod_manager_role_ids"] = self.mod_manager_role_ids
        if self.mod_manager_user_ids:
            payload["mod_manager_user_ids"] = self.mod_manager_user_ids
        if self.vote_threshold != DEFAULT_VOTE_THRESHOLD:
            payload["vote_threshold"] = self.vote_threshold
        if self.vote_voters:
            payload["vote_voters"] = self.vote_voters
        if self.ping_role_ids:
            payload["ping_role_ids"] = self.ping_role_ids
        if self.command_channel_ids:
            payload["command_channel_ids"] = self.command_channel_ids
        if self.active_mod_scene_vc_ids:
            payload["active_mod_scene_vc_ids"] = self.active_mod_scene_vc_ids
        if self.ticket_general_role_ids:
            payload["ticket_general_role_ids"] = self.ticket_general_role_ids
        if self.ticket_ia_role_ids:
            payload["ticket_ia_role_ids"] = self.ticket_ia_role_ids
        if self.ticket_executive_role_ids:
            payload["ticket_executive_role_ids"] = self.ticket_executive_role_ids
        if self.ticket_categories:
            validated_cats = _as_ticket_categories(self.ticket_categories)
            if validated_cats:
                payload["ticket_categories"] = validated_cats
        if self.ticket_per_category_limit:
            payload["ticket_per_category_limit"] = True
        if not self.ticket_require_modal:
            payload["ticket_require_modal"] = False
        if self.dj_role_ids:
            payload["dj_role_ids"] = self.dj_role_ids
        if self.erlc_log_feeds:
            payload["erlc_log_feeds"] = self.erlc_log_feeds
        if self.join_role_ids:
            payload["join_role_ids"] = self.join_role_ids
        if self.reaction_role_mappings:
            validated_mappings = _as_reaction_role_mappings(self.reaction_role_mappings)
            if validated_mappings:
                payload["reaction_role_mappings"] = validated_mappings
        return payload

    def resolve_authorization(self) -> str:
        """Return per-guild authorization if set, otherwise fall back to ERLC_GLOBAL_AUTHORIZATION."""
        return self.authorization or get_global_erlc_authorization()

    def has_credentials(self) -> bool:
        return bool(self.server_key and self.resolve_authorization())

    def credential_pair(self) -> tuple[str, str]:
        return (self.resolve_authorization(), self.server_key)

    def is_authorized(self, member: discord.Member) -> bool:
        if is_bot_owner(member):
            return True
        perms = getattr(member, "guild_permissions", None)
        if perms is not None and (
            bool(getattr(perms, "administrator", False))
            or bool(getattr(perms, "manage_guild", False))
        ):
            return True
        uid = getattr(member, "id", None)
        if isinstance(uid, int) and not isinstance(uid, bool):
            if uid in self.mod_manager_user_ids or uid in self.admin_user_ids:
                return True
        return any(
            role.id in self.allowed_role_ids
            or role.id in self.admin_role_ids
            or role.id in self.mod_manager_role_ids
            for role in member.roles
        )

    def is_dj(self, member: discord.Member) -> bool:
        """Return True if ``member`` has DJ/music-control rights in this guild."""
        if not self.dj_role_ids:
            return True
        if self.is_authorized(member):
            return True
        return any(role.id in self.dj_role_ids for role in member.roles)

    def ticket_roles_for_category(self, category_key: str) -> list[int]:
        for cat in self.ticket_categories:
            if cat.get("key") == category_key:
                return list(_as_int_list(cat.get("role_ids")))
        if category_key == "general":
            return list(self.ticket_general_role_ids)
        if category_key == "internal_affairs":
            return list(self.ticket_ia_role_ids)
        if category_key == "executive":
            return list(self.ticket_executive_role_ids)
        return []

    def ticket_category_id_for(self, category_key: str) -> int | None:
        for cat in self.ticket_categories:
            if cat.get("key") == category_key:
                cid = _as_optional_int(cat.get("category_id"))
                if cid is not None:
                    return cid
        if category_key == "general" and self.ticket_general_category_id is not None:
            return self.ticket_general_category_id
        if category_key == "internal_affairs" and self.ticket_ia_category_id is not None:
            return self.ticket_ia_category_id
        if category_key == "executive" and self.ticket_executive_category_id is not None:
            return self.ticket_executive_category_id
        return self.ticket_category_id

    def resolve_server_name(self, data: dict[str, Any] | None = None) -> str:
        return str(
            (data or {}).get("Name")
            or self.session_server_name
            or self.server_name
            or "ER:LC Server"
        )

    def resolve_join_key(self, data: dict[str, Any] | None = None) -> str | None:
        raw = (data or {}).get("JoinKey")
        if isinstance(raw, str) and raw.strip() and raw != "Unavailable":
            return raw.strip()
        if self.session_join_key and self.session_join_key != "Unavailable":
            return self.session_join_key
        return None


class ConfigStore:
    """Thread/async-safe per-guild configuration store backed by SQLite + optional JSON sync."""

    def __init__(
        self,
        path: Path,
        cipher: SecretCipher | None = None,
        *,
        db: BotDatabase | None = None,
    ) -> None:
        self.path = path
        self.cipher = cipher if cipher is not None else SecretCipher()
        self.db = db
        self._write_lock = asyncio.Lock()
        self._json_dirty = False
        self.guilds: dict[str, GuildConfig] = self._load()

    def _load(self) -> dict[str, GuildConfig]:
        configs: dict[str, GuildConfig] = {}

        # 1. Load from SQLite first when available
        if self.db is not None:
            for guild_id, entry in self.db.load_all_guild_configs().items():
                configs[guild_id] = GuildConfig.from_dict(entry, cipher=self.cipher)

        # 2. Load/migrate any entries from legacy guilds.json
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                logger.exception("Could not load %s", self.path)
                raw = {}

            if isinstance(raw, dict):
                migrated = 0
                for guild_id, entry in raw.items():
                    if (
                        isinstance(guild_id, str)
                        and isinstance(entry, dict)
                        and guild_id not in configs
                    ):
                        cfg = GuildConfig.from_dict(entry, cipher=self.cipher)
                        configs[guild_id] = cfg
                        if self.db is not None:
                            self.db.upsert_guild_config(
                                guild_id,
                                cfg.to_dict(cipher=self.cipher),
                                removed_at=cfg.removed_at,
                            )
                            migrated += 1
                if migrated:
                    logger.info(
                        "Migrated %d guild config(s) from %s into SQLite.",
                        migrated,
                        self.path,
                    )

        return configs

    def _write_snapshot(self, serialized: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        content = json.dumps(serialized, indent=2)
        temporary_path = self.path.with_suffix(".tmp")
        temporary_path.write_text(content, encoding="utf-8")
        try:
            temporary_path.replace(self.path)
        except OSError as exc:
            if exc.errno not in (errno.EBUSY, errno.EXDEV):
                raise
            # Single-file Docker bind mounts (e.g. ./guilds.json:/app/guilds.json)
            # cannot be atomically replaced via rename(2); write in place instead.
            self.path.write_text(content, encoding="utf-8")
            temporary_path.unlink(missing_ok=True)
        self._json_dirty = False

    def _persist_one_sync(
        self, guild_id: str, config: GuildConfig, *, sync_json: bool = True
    ) -> None:
        payload = config.to_dict(cipher=self.cipher)
        if self.db is not None:
            self.db.upsert_guild_config(guild_id, payload, removed_at=config.removed_at)
            if not sync_json:
                self._json_dirty = True
                return
        if self.path.suffix == ".json":
            serialized = {
                gid: cfg.to_dict(cipher=self.cipher)
                for gid, cfg in self.guilds.items()
            }
            self._write_snapshot(serialized)

    def flush_json_snapshot(self) -> None:
        """Write the full guilds.json snapshot if SQLite-only hot writes dirtied it."""
        if not self._json_dirty or self.path.suffix != ".json":
            return
        serialized = {
            gid: cfg.to_dict(cipher=self.cipher)
            for gid, cfg in self.guilds.items()
        }
        self._write_snapshot(serialized)

    def save(self) -> None:
        serialized = {
            guild_id: config.to_dict(cipher=self.cipher)
            for guild_id, config in self.guilds.items()
        }
        if self.db is not None:
            for guild_id, payload in serialized.items():
                cfg = self.guilds[guild_id]
                self.db.upsert_guild_config(guild_id, payload, removed_at=cfg.removed_at)
        if self.path.suffix == ".json":
            self._write_snapshot(serialized)

    async def save_async(
        self, guild_id: int | None = None, *, sync_json: bool = True
    ) -> None:
        async with self._write_lock:
            if guild_id is not None and str(guild_id) in self.guilds:
                gid_str = str(guild_id)
                cfg = self.guilds[gid_str]
                await asyncio.to_thread(
                    self._persist_one_sync, gid_str, cfg, sync_json=sync_json
                )
                return
            await asyncio.to_thread(self.save)

    def get(self, guild_id: int, *, include_removed: bool = False) -> GuildConfig | None:
        cfg = self.guilds.get(str(guild_id))
        if cfg is None:
            return None
        if not include_removed and cfg.removed_at is not None:
            return None
        return cfg

    def set(self, guild_id: int, config: GuildConfig) -> None:
        config.removed_at = None
        self.guilds[str(guild_id)] = config
        self._persist_one_sync(str(guild_id), config)

    async def set_async(self, guild_id: int, config: GuildConfig) -> None:
        config.removed_at = None
        self.guilds[str(guild_id)] = config
        await self.save_async(guild_id)

    async def soft_delete_async(self, guild_id: int) -> bool:
        """Mark a guild config as removed with a timestamp instead of wiping immediately."""
        cfg = self.guilds.get(str(guild_id))
        if cfg is None:
            return False
        cfg.removed_at = time.time()
        await self.save_async(guild_id)
        return True

    async def restore_async(self, guild_id: int) -> bool:
        """Restore a soft-deleted guild config when the bot re-joins the server."""
        cfg = self.guilds.get(str(guild_id))
        if cfg is None or cfg.removed_at is None:
            return False
        cfg.removed_at = None
        await self.save_async(guild_id)
        return True

    async def prune_soft_deleted_async(
        self, grace_seconds: float = GUILD_SOFT_DELETE_GRACE_SECONDS
    ) -> list[str]:
        """Permanently remove guild configs soft-deleted longer than ``grace_seconds`` ago."""
        cutoff = time.time() - grace_seconds
        expired = [
            gid
            for gid, cfg in self.guilds.items()
            if cfg.removed_at is not None and cfg.removed_at <= cutoff
        ]
        if not expired:
            return []
        async with self._write_lock:
            for gid in expired:
                self.guilds.pop(gid, None)
            if self.db is not None:
                await asyncio.to_thread(self.db.prune_soft_deleted_guilds, cutoff)
            if self.path.suffix == ".json":
                serialized = {
                    gid: cfg.to_dict(cipher=self.cipher)
                    for gid, cfg in self.guilds.items()
                }
                await asyncio.to_thread(self._write_snapshot, serialized)
        return expired

    async def remove_async(self, guild_id: int) -> None:
        if self.guilds.pop(str(guild_id), None) is not None:
            async with self._write_lock:
                if self.db is not None:
                    await asyncio.to_thread(self.db.delete_guild_config, str(guild_id))
                if self.path.suffix == ".json":
                    serialized = {
                        gid: cfg.to_dict(cipher=self.cipher)
                        for gid, cfg in self.guilds.items()
                    }
                    await asyncio.to_thread(self._write_snapshot, serialized)

    def items(self, *, include_removed: bool = False) -> list[tuple[str, GuildConfig]]:
        if include_removed:
            return list(self.guilds.items())
        return [
            (gid, cfg)
            for gid, cfg in self.guilds.items()
            if cfg.removed_at is None
        ]
