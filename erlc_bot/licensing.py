"""Open-source license key authority, self-hosted client, and unified access gate."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import platform
import secrets
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

import aiohttp

from erlc_bot import __version__
from erlc_bot.config import GuildConfig, SecretCipher
from erlc_bot.emojis import em

if TYPE_CHECKING:
    import discord

    from erlc_bot.database import BotDatabase
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

ALL_FEATURES: tuple[str, ...] = (
    "erlc",
    "sessions",
    "tickets",
    "music",
    "staff_management",
    "feedback",
    "mod_scenes",
    "autoroles",
    "welcome",
    "stats_channels",
    "dashboard",
)

FEATURE_LABELS: dict[str, str] = {
    "erlc": "ER:LC Commands & Live Feeds",
    "sessions": "Sessions (/ssv, /ss, /ssd, /su)",
    "tickets": "Tickets & Transcripts",
    "music": "Music Player",
    "staff_management": "Staff Management (Shifts, LOA, Promotions & Infractions)",
    "feedback": "Staff Feedback",
    "mod_scenes": "Join-to-Create Mod Scenes",
    "autoroles": "Auto-Roles & Reaction Roles",
    "welcome": "Welcome Messages",
    "stats_channels": "Live Stats Channels",
    "dashboard": "Server Web Dashboard",
}

VALID_KEY_TYPES: tuple[str, ...] = ("both", "hosted", "self_hosted")
VALID_KEY_STATUSES: tuple[str, ...] = ("active", "suspended", "revoked")

COMMAND_FEATURE_MAP: dict[str, str] = {
    # ER:LC
    "command": "erlc",
    "players": "erlc",
    "serverinfo": "erlc",
    "erlc": "erlc",
    "case": "erlc",
    "modlog": "erlc",
    "upload": "erlc",
    "roblox": "erlc",
    "bolo": "erlc",
    # Sessions
    "ssv": "sessions",
    "ss": "sessions",
    "ssd": "sessions",
    "su": "sessions",
    "ssu": "sessions",
    # Tickets
    "ticket": "tickets",
    "escalate": "tickets",
    # Music
    "play": "music",
    "playlist": "music",
    "savedplaylist": "music",
    "skip": "music",
    "shuffle": "music",
    "pause": "music",
    "resume": "music",
    "replay": "music",
    "247": "music",
    "volume": "music",
    "queue": "music",
    "remove": "music",
    "clear": "music",
    "nowplaying": "music",
    "loop": "music",
    "stop": "music",
    # Staff Management
    "promote": "staff_management",
    "demote": "staff_management",
    "infraction": "staff_management",
    "shift": "staff_management",
    "loa": "staff_management",
    "apply": "staff_management",
    "applications": "staff_management",
    # Auto-Roles
    "autorole": "autoroles",
    # Feedback & Community Suggestions
    "staff": "feedback",
    "suggest": "feedback",
    "suggestion": "feedback",
}

EXEMPT_COMMANDS: frozenset[str] = frozenset({"activate", "license"})

KEY_PREFIX = "erlc_live_"
DEFAULT_LICENSE_SERVER_URL = "https://vector.joeysamf.dev"
DEFAULT_LICENSE_GRACE_SECONDS = 900.0  # 15 minutes for transient network outages
INSTANCE_ACTIVE_WINDOW_SECONDS = 600.0  # 10 minutes for concurrent instance cap
INSTANCE_ONLINE_THRESHOLD_SECONDS = 180.0  # 3 minutes for online badge in /admin


class LicenseValidationError(RuntimeError):
    """Raised when a self-hosted bot cannot validate its BOT_LICENSE_KEY on startup."""


@dataclass(slots=True)
class AccessDecision:
    allowed: bool
    reason: str = ""
    license_id: str | None = None


def default_features() -> dict[str, bool]:
    return {feat: True for feat in ALL_FEATURES}


def normalize_features(raw: dict[str, Any] | None) -> dict[str, bool]:
    result = default_features()
    if isinstance(raw, dict):
        if (
            "staff_management" not in raw
            and "shifts" in raw
            and isinstance(raw["shifts"], bool)
        ):
            result["staff_management"] = raw["shifts"]
        for feat in ALL_FEATURES:
            if feat in raw and isinstance(raw[feat], bool):
                result[feat] = raw[feat]
    return result


def normalize_feature_overrides(raw: dict[str, Any] | None) -> dict[str, bool]:
    result: dict[str, bool] = {}
    if isinstance(raw, dict):
        if (
            "staff_management" not in raw
            and "shifts" in raw
            and isinstance(raw["shifts"], bool)
        ):
            result["staff_management"] = raw["shifts"]
        for feat in ALL_FEATURES:
            if feat in raw and isinstance(raw[feat], bool):
                result[feat] = raw[feat]
    return result


def generate_license_key() -> tuple[str, str, str]:
    """Generate a high-entropy key and return ``(raw_key, sha256_hash, display_prefix)``."""
    raw_key = f"{KEY_PREFIX}{secrets.token_urlsafe(32)}"
    return raw_key, hash_license_key(raw_key), f"{raw_key[:16]}..."


def hash_license_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.strip().encode("utf-8")).hexdigest()


def parse_id_set(raw: str | None) -> set[int]:
    result: set[int] = set()
    if not raw:
        return result
    for part in raw.replace(";", ",").split(","):
        cleaned = part.strip()
        if cleaned.isdigit():
            result.add(int(cleaned))
    return result


def is_https_or_local(url: str) -> bool:
    parsed = urlparse(url.strip())
    if parsed.scheme == "https":
        return bool(parsed.netloc)
    if parsed.scheme == "http":
        host = (parsed.hostname or "").lower()
        return host in {"127.0.0.1", "localhost", "::1"}
    return False


def utc_day_str(ts: float | None = None) -> str:
    dt = datetime.now(timezone.utc) if ts is None else datetime.fromtimestamp(ts, tz=timezone.utc)
    return dt.strftime("%Y-%m-%d")


def utc_day_ago(days: int) -> str:
    dt = datetime.now(timezone.utc) - timedelta(days=max(0, days))
    return dt.strftime("%Y-%m-%d")


def feature_for_command(top_level_command: str | None) -> str | None:
    if not top_level_command:
        return None
    return COMMAND_FEATURE_MAP.get(top_level_command.strip().lower())


def is_key_expired(key_record: dict[str, Any], now: float | None = None) -> bool:
    exp = key_record.get("expires_at")
    if exp is None:
        return False
    ts = time.time() if now is None else now
    return float(exp) <= ts


def compute_effective_features(
    key_features: dict[str, Any] | None,
    guild_overrides: dict[str, Any] | None = None,
) -> dict[str, bool]:
    eff = normalize_features(key_features)
    for feat, val in normalize_feature_overrides(guild_overrides).items():
        eff[feat] = val
    return eff


# ---------------------------------------------------------------------------
# Server-Side License Authority (runs when LICENSE_SERVER_MODE=1)
# ---------------------------------------------------------------------------


class LicenseAuthority:
    """Central license manager backed by SQLite + Fernet-encrypted GuildConfig snapshots."""

    def __init__(
        self,
        db: BotDatabase,
        cipher: SecretCipher | None = None,
    ) -> None:
        self.db = db
        self.cipher = cipher if cipher is not None else SecretCipher()
        if not self.cipher.enabled:
            logger.warning(
                "LicenseAuthority initialized without CONFIG_ENCRYPTION_KEY; "
                "synced GuildConfig snapshots will NOT be Fernet-encrypted at rest."
            )

    def _encrypt_config_dict(self, payload: dict[str, Any]) -> str:
        encoded = json.dumps(payload, separators=(",", ":"))
        return self.cipher.encrypt(encoded)

    def _decrypt_config_dict(self, ciphertext: str | None) -> dict[str, Any] | None:
        if not ciphertext:
            return None
        raw = self.cipher.decrypt(ciphertext)
        if not raw:
            return None
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None

    # ---- Key lifecycle ----

    def create_key(
        self,
        *,
        label: str,
        created_by: int,
        notes: str = "",
        key_type: str = "both",
        max_guilds: int = 1,
        max_instances: int = 1,
        features: dict[str, bool] | None = None,
        expires_at: float | None = None,
    ) -> tuple[dict[str, Any], str]:
        cleaned_label = label.strip()[:120] or "Unnamed Key"
        cleaned_type = key_type if key_type in VALID_KEY_TYPES else "both"
        license_id = uuid.uuid4().hex[:16]
        raw_key, key_hash, key_prefix = generate_license_key()
        norm_features = normalize_features(features)
        record = self.db.create_license_key(
            license_id=license_id,
            key_hash=key_hash,
            key_prefix=key_prefix,
            label=cleaned_label,
            notes=notes.strip()[:500],
            key_type=cleaned_type,
            max_guilds=max(1, int(max_guilds)),
            max_instances=max(1, int(max_instances)),
            features=norm_features,
            expires_at=expires_at,
            created_by=created_by,
        )
        self.db.add_license_audit(
            actor=f"owner:{created_by}",
            action="key_created",
            license_id=license_id,
            details={
                "label": cleaned_label,
                "key_type": cleaned_type,
                "max_guilds": record["max_guilds"],
                "max_instances": record["max_instances"],
            },
        )
        return record, raw_key

    def update_key(
        self,
        license_id: str,
        *,
        actor: str,
        label: str,
        notes: str,
        key_type: str,
        max_guilds: int,
        max_instances: int,
        features: dict[str, bool],
        expires_at: float | None,
    ) -> dict[str, Any] | None:
        cleaned_type = key_type if key_type in VALID_KEY_TYPES else "both"
        updated = self.db.update_license_key(
            license_id,
            label=label.strip()[:120] or "Unnamed Key",
            notes=notes.strip()[:500],
            key_type=cleaned_type,
            max_guilds=max(1, int(max_guilds)),
            max_instances=max(1, int(max_instances)),
            features=normalize_features(features),
            expires_at=expires_at,
        )
        if updated is not None:
            self.db.add_license_audit(
                actor=actor,
                action="key_updated",
                license_id=license_id,
                details={
                    "label": updated["label"],
                    "key_type": updated["key_type"],
                    "max_guilds": updated["max_guilds"],
                    "max_instances": updated["max_instances"],
                },
            )
        return updated

    def set_key_status(
        self, license_id: str, status: str, *, actor: str
    ) -> dict[str, Any] | None:
        if status not in VALID_KEY_STATUSES:
            raise ValueError(f"Invalid status: {status}")
        revoked_at = time.time() if status == "revoked" else None
        updated = self.db.set_license_key_status(
            license_id, status, revoked_at=revoked_at
        )
        if updated is not None:
            self.db.add_license_audit(
                actor=actor,
                action=f"key_{status}",
                license_id=license_id,
                details={"status": status},
            )
        return updated

    def delete_key(self, license_id: str, *, actor: str) -> bool:
        existing = self.db.get_license_key_by_id(license_id)
        if existing is None:
            return False
        self.db.add_license_audit(
            actor=actor,
            action="key_deleted",
            license_id=license_id,
            details={"label": existing["label"], "key_prefix": existing["key_prefix"]},
        )
        return self.db.delete_license_key(license_id)

    # ---- Guild activation & policy controls ----

    def bind_guild_by_raw_key(
        self,
        raw_key: str,
        *,
        guild_id: int | str,
        guild_name: str = "",
        member_count: int = 0,
        icon_url: str | None = None,
        mode: str = "hosted",
        actor: str = "guild",
    ) -> tuple[bool, str, dict[str, Any] | None]:
        cleaned = raw_key.strip()
        if not cleaned:
            return False, "Please provide a valid license key.", None

        key_rec = self.db.get_license_key_by_hash(hash_license_key(cleaned))
        if key_rec is None:
            return False, "Invalid license key.", None
        if key_rec["status"] == "revoked":
            return False, "This license key has been revoked.", None
        if key_rec["status"] == "suspended":
            return False, "This license key is currently suspended.", None
        if is_key_expired(key_rec):
            return False, "This license key has expired.", None
        if key_rec["key_type"] not in (mode, "both"):
            return (
                False,
                f"This key is restricted to `{key_rec['key_type']}` deployments and cannot be used in `{mode}` mode.",
                None,
            )

        gid = str(guild_id)
        existing = self.db.get_license_guild(gid)
        if existing is None or existing["license_id"] != key_rec["id"]:
            current_count = self.db.count_license_guilds(key_rec["id"])
            if current_count >= key_rec["max_guilds"]:
                return (
                    False,
                    f"This license key has already reached its server limit ({current_count}/{key_rec['max_guilds']}).",
                    None,
                )

        bound = self.db.upsert_license_guild(
            guild_id=gid,
            license_id=key_rec["id"],
            mode=mode,
            guild_name=guild_name,
            member_count=member_count,
            icon_url=icon_url,
        )
        self.db.touch_license_key_last_used(key_rec["id"])
        self.db.add_license_audit(
            actor=actor,
            action="guild_activated",
            license_id=key_rec["id"],
            guild_id=gid,
            details={"guild_name": guild_name, "mode": mode},
        )
        return True, f"Activated with license `{key_rec['key_prefix']}` ({key_rec['label']}).", bound

    def auto_provision_hosted_guild(
        self,
        *,
        guild_id: int | str,
        guild_name: str = "",
        member_count: int = 0,
        icon_url: str | None = None,
        actor_user_id: int = 0,
    ) -> tuple[bool, dict[str, Any] | None, str | None]:
        """Auto-generate a hosted license key and bind ``guild_id`` if not yet provisioned.

        Returns ``(newly_created, key_record, raw_key)``. If the guild already has a
        license binding (whether active, suspended, or revoked), returns
        ``(False, existing_key, None)`` without issuing a duplicate key or bypassing
        owner suspension/revocation.
        """
        gid = str(guild_id)
        existing = self.db.get_license_guild(gid)
        if existing is not None:
            existing_key = self.db.get_license_key_by_id(existing["license_id"])
            return False, existing_key, None

        label = f"Auto: {(guild_name or gid).strip()}"[:120]
        key_rec, raw_key = self.create_key(
            label=label,
            created_by=actor_user_id,
            notes=f"Auto-generated on /setup completion for guild {gid}.",
            key_type="hosted",
            max_guilds=1,
            max_instances=1,
        )
        self.db.upsert_license_guild(
            guild_id=gid,
            license_id=key_rec["id"],
            mode="hosted",
            guild_name=guild_name,
            member_count=member_count,
            icon_url=icon_url,
        )
        self.db.touch_license_key_last_used(key_rec["id"])
        self.db.add_license_audit(
            actor=f"setup:{actor_user_id}",
            action="guild_auto_activated",
            license_id=key_rec["id"],
            guild_id=gid,
            details={"guild_name": guild_name, "mode": "hosted"},
        )
        return True, key_rec, raw_key

    @staticmethod
    def is_auto_generated_key(key_rec: dict[str, Any] | None) -> bool:
        if not isinstance(key_rec, dict):
            return False
        label = str(key_rec.get("label") or "")
        notes = str(key_rec.get("notes") or "")
        return label.startswith("Auto: ") and "Auto-generated on /setup completion" in notes

    def cleanup_auto_license_on_guild_remove(self, guild_id: int | str) -> bool:
        """Remove an active auto-generated key & binding when a server removes the bot.

        Does NOT blacklist the server — if it re-invites the bot later, it can run
        ``/setup`` again cleanly. Leaves manual keys and owner-suspended/revoked
        keys intact.
        """
        gid = str(guild_id)
        guild_rec = self.db.get_license_guild(gid)
        if guild_rec is None:
            return False
        if not guild_rec["enabled"] or guild_rec.get("force_leave"):
            return False

        key_rec = self.db.get_license_key_by_id(guild_rec["license_id"])
        if key_rec is None or key_rec.get("status") != "active":
            return False
        if not self.is_auto_generated_key(key_rec):
            return False

        # Only delete the key if no other guild is bound to it
        bound_count = self.db.count_license_guilds(key_rec["id"])
        self.db.delete_license_guild(gid)
        if bound_count <= 1:
            self.db.delete_license_key(key_rec["id"])
        self.db.add_license_audit(
            actor="system:guild_remove",
            action="auto_key_removed_on_leave",
            license_id=key_rec["id"],
            guild_id=gid,
            details={"label": key_rec["label"], "key_prefix": key_rec["key_prefix"]},
        )
        return True

    def bind_guild_by_license_id(
        self,
        license_id: str,
        *,
        guild_id: int | str,
        guild_name: str = "",
        member_count: int = 0,
        icon_url: str | None = None,
        mode: str = "hosted",
        actor: str = "owner",
    ) -> tuple[bool, str]:
        key_rec = self.db.get_license_key_by_id(license_id)
        if key_rec is None:
            return False, "License key not found."
        gid = str(guild_id).strip()
        if not gid.isdigit():
            return False, "Guild ID must be a numeric Discord server ID."
        existing = self.db.get_license_guild(gid)
        if existing is None or existing["license_id"] != license_id:
            current_count = self.db.count_license_guilds(license_id)
            if current_count >= key_rec["max_guilds"]:
                return (
                    False,
                    f"Key has reached its max_guilds limit ({current_count}/{key_rec['max_guilds']}). Increase max_guilds first.",
                )
        self.db.upsert_license_guild(
            guild_id=gid,
            license_id=license_id,
            mode=mode,
            guild_name=guild_name,
            member_count=member_count,
            icon_url=icon_url,
        )
        self.db.add_license_audit(
            actor=actor,
            action="guild_bound_manual",
            license_id=license_id,
            guild_id=gid,
            details={"guild_name": guild_name, "mode": mode},
        )
        return True, f"Bound server `{gid}` to key `{key_rec['label']}`."

    def update_guild_access(
        self,
        guild_id: str | int,
        *,
        enabled: bool,
        feature_overrides: dict[str, bool],
        actor: str,
    ) -> dict[str, Any] | None:
        cleaned = normalize_feature_overrides(feature_overrides)
        updated = self.db.update_license_guild_access(
            guild_id, enabled=enabled, feature_overrides=cleaned
        )
        if updated is not None:
            self.db.add_license_audit(
                actor=actor,
                action="guild_access_updated",
                license_id=updated["license_id"],
                guild_id=str(guild_id),
                details={"enabled": enabled, "feature_overrides": cleaned},
            )
        return updated

    def request_guild_leave(
        self, guild_id: str | int, *, actor: str
    ) -> dict[str, Any] | None:
        guild_rec = self.db.get_license_guild(guild_id)
        if guild_rec is None:
            return None
        self.db.set_license_guild_force_leave(guild_id, True)
        self.db.update_license_guild_access(
            guild_id,
            enabled=False,
            feature_overrides=guild_rec["feature_overrides"],
        )
        self.db.add_license_audit(
            actor=actor,
            action="guild_force_leave",
            license_id=guild_rec["license_id"],
            guild_id=str(guild_id),
            details={"mode": guild_rec["mode"]},
        )
        return self.db.get_license_guild(guild_id)

    def unbind_guild(self, guild_id: str | int, *, actor: str) -> bool:
        existing = self.db.get_license_guild(guild_id)
        if existing is None:
            return False
        self.db.add_license_audit(
            actor=actor,
            action="guild_unbound",
            license_id=existing["license_id"],
            guild_id=str(guild_id),
            details={"guild_name": existing["guild_name"]},
        )
        return self.db.delete_license_guild(guild_id)

    # ---- Hosted guild access check & snapshot sync ----

    def check_hosted_guild_access(
        self,
        guild_id: int | str,
        *,
        feature: str | None = None,
        exempt_guild_ids: set[int] | None = None,
    ) -> AccessDecision:
        try:
            gid_int = int(guild_id)
        except (TypeError, ValueError):
            gid_int = -1
        if exempt_guild_ids and gid_int in exempt_guild_ids:
            return AccessDecision(allowed=True)

        guild_rec = self.db.get_license_guild(str(guild_id))
        if guild_rec is None:
            return AccessDecision(
                allowed=False,
                reason="🔑 This server is not activated yet. Ask a server admin to run `/activate <key>`.",
            )

        key_rec = self.db.get_license_key_by_id(guild_rec["license_id"])
        if key_rec is None:
            return AccessDecision(
                allowed=False,
                reason="🔑 This server's license key is no longer valid. Ask an admin to run `/activate <key>`.",
            )

        if key_rec["status"] == "revoked":
            return AccessDecision(
                allowed=False,
                reason="⛔ This server's license key has been revoked by the bot owner.",
                license_id=key_rec["id"],
            )
        if key_rec["status"] == "suspended":
            return AccessDecision(
                allowed=False,
                reason="⏸️ This server's license key is currently suspended by the bot owner.",
                license_id=key_rec["id"],
            )
        if is_key_expired(key_rec):
            return AccessDecision(
                allowed=False,
                reason="⌛ This server's license key has expired. Contact the bot owner to renew.",
                license_id=key_rec["id"],
            )
        if not guild_rec["enabled"]:
            return AccessDecision(
                allowed=False,
                reason="⏸️ Bot access is currently suspended for this server.",
                license_id=key_rec["id"],
            )

        if feature is not None:
            eff = compute_effective_features(
                key_rec["features"], guild_rec["feature_overrides"]
            )
            if not eff.get(feature, True):
                label = FEATURE_LABELS.get(feature, feature)
                return AccessDecision(
                    allowed=False,
                    reason=f"🚫 **{label}** is disabled for this server.",
                    license_id=key_rec["id"],
                )

        return AccessDecision(allowed=True, license_id=key_rec["id"])

    def sync_hosted_guild_snapshot(
        self,
        guild_id: int | str,
        config: GuildConfig | None,
        *,
        guild_name: str = "",
        member_count: int = 0,
        icon_url: str | None = None,
    ) -> None:
        guild_rec = self.db.get_license_guild(str(guild_id))
        if guild_rec is None:
            return
        self.db.upsert_license_guild(
            guild_id=str(guild_id),
            license_id=guild_rec["license_id"],
            mode=guild_rec["mode"],
            instance_id=guild_rec["instance_id"],
            guild_name=guild_name or guild_rec["guild_name"],
            member_count=member_count or guild_rec["member_count"],
            icon_url=icon_url or guild_rec["icon_url"],
        )
        if config is not None:
            ciphertext = self._encrypt_config_dict(config.to_dict(cipher=None))
            self.db.upsert_license_guild_snapshot(
                guild_id=str(guild_id),
                license_id=guild_rec["license_id"],
                config_ciphertext=ciphertext,
            )

    def get_guild_config_snapshot(
        self,
        guild_id: int | str,
        *,
        bot: ErlcBot | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Return ``(plaintext_config_dict, snapshot_meta)`` for owner inspection/editing."""
        snap = self.db.get_license_guild_snapshot(str(guild_id))
        guild_rec = self.db.get_license_guild(str(guild_id))

        # Prefer live ConfigStore for hosted guilds on this instance
        if bot is not None and (guild_rec is None or guild_rec["mode"] == "hosted"):
            try:
                live_cfg = bot.config_store.get(int(guild_id), include_removed=True)
            except (TypeError, ValueError):
                live_cfg = None
            if live_cfg is not None:
                return live_cfg.to_dict(cipher=None), snap

        if snap is None:
            return None, None
        raw = snap["pending_override_ciphertext"] or snap["config_ciphertext"]
        return self._decrypt_config_dict(raw), snap

    def save_guild_config_from_admin(
        self,
        guild_id: int | str,
        config_dict: dict[str, Any],
        *,
        actor: str,
        bot: ErlcBot | None = None,
    ) -> tuple[bool, str]:
        cfg = GuildConfig.from_dict(config_dict, cipher=None)
        normalized = cfg.to_dict(cipher=None)
        guild_rec = self.db.get_license_guild(str(guild_id))
        ciphertext = self._encrypt_config_dict(normalized)

        is_hosted = guild_rec is None or guild_rec["mode"] == "hosted"
        if is_hosted and bot is not None:
            try:
                gid_int = int(guild_id)
            except (TypeError, ValueError):
                return False, "Invalid guild ID."
            bot.config_store.set(gid_int, cfg)
            if guild_rec is not None:
                self.db.upsert_license_guild_snapshot(
                    guild_id=str(guild_id),
                    license_id=guild_rec["license_id"],
                    config_ciphertext=ciphertext,
                )
            self.db.add_license_audit(
                actor=actor,
                action="guild_config_edited",
                license_id=guild_rec["license_id"] if guild_rec else None,
                guild_id=str(guild_id),
                details={"mode": "hosted"},
            )
            return True, "Saved configuration directly to hosted bot."

        if guild_rec is None:
            return False, "Guild is not registered under any license key."

        rev = self.db.set_license_guild_override(
            guild_id=str(guild_id),
            license_id=guild_rec["license_id"],
            override_ciphertext=ciphertext,
        )
        self.db.add_license_audit(
            actor=actor,
            action="guild_config_override_queued",
            license_id=guild_rec["license_id"],
            guild_id=str(guild_id),
            details={"mode": "self_hosted", "override_revision": rev},
        )
        return True, f"Saved configuration override (rev #{rev}); will sync on next heartbeat."

    # ---- Self-hosted API endpoints logic ----

    def _build_guild_policies(
        self,
        key_rec: dict[str, Any],
        reported_guild_ids: list[str] | None = None,
    ) -> dict[str, dict[str, Any]]:
        bound_rows = self.db.list_license_guilds(license_id=key_rec["id"])
        bound_by_id = {row["guild_id"]: row for row in bound_rows}
        policies: dict[str, dict[str, Any]] = {}

        all_ids = set(bound_by_id.keys())
        if reported_guild_ids:
            all_ids.update(str(gid) for gid in reported_guild_ids)

        for gid in all_ids:
            row = bound_by_id.get(gid)
            if row is None:
                policies[gid] = {
                    "allowed": False,
                    "enabled": False,
                    "reason": f"Server limit ({key_rec['max_guilds']}) reached for this license key.",
                    "features": compute_effective_features(key_rec["features"]),
                    "force_leave": False,
                    "config_override": None,
                    "override_revision": 0,
                }
                continue

            snap = self.db.get_license_guild_snapshot(gid)
            override_dict: dict[str, Any] | None = None
            override_rev = 0
            if snap is not None and snap["pending_override_ciphertext"]:
                override_dict = self._decrypt_config_dict(snap["pending_override_ciphertext"])
                override_rev = int(snap["override_revision"])

            eff = compute_effective_features(
                key_rec["features"], row["feature_overrides"]
            )
            policies[gid] = {
                "allowed": bool(row["enabled"]) and not bool(row["force_leave"]),
                "enabled": bool(row["enabled"]),
                "reason": "" if row["enabled"] else "Bot access is suspended for this server.",
                "features": eff,
                "force_leave": bool(row["force_leave"]),
                "config_override": override_dict,
                "override_revision": override_rev,
            }
        return policies

    def validate_self_hosted(
        self,
        raw_key: str,
        *,
        instance_id: str,
        bot_user_id: str | None = None,
        bot_username: str = "",
        bot_version: str = "",
        host_label: str = "",
        remote_ip: str = "",
    ) -> tuple[int, dict[str, Any]]:
        cleaned = raw_key.strip()
        if not cleaned:
            return 401, {"valid": False, "status": "invalid", "reason": "Missing license key."}

        key_rec = self.db.get_license_key_by_hash(hash_license_key(cleaned))
        if key_rec is None:
            return 401, {"valid": False, "status": "invalid", "reason": "Invalid license key."}

        if key_rec["status"] == "revoked":
            return 403, {
                "valid": False,
                "status": "revoked",
                "reason": "This license key has been revoked.",
            }
        if key_rec["status"] == "suspended":
            return 403, {
                "valid": False,
                "status": "suspended",
                "reason": "This license key is currently suspended.",
            }
        if is_key_expired(key_rec):
            return 403, {
                "valid": False,
                "status": "expired",
                "reason": "This license key has expired.",
            }
        if key_rec["key_type"] not in ("self_hosted", "both"):
            return 403, {
                "valid": False,
                "status": "wrong_type",
                "reason": "This license key is only valid for the hosted bot, not self-hosting.",
            }

        inst_id = (instance_id or "").strip()[:80] or uuid.uuid4().hex
        now = time.time()
        existing_instances = self.db.list_license_instances(license_id=key_rec["id"])
        active_other = [
            inst
            for inst in existing_instances
            if inst["instance_id"] != inst_id
            and (now - inst["last_heartbeat_at"]) <= INSTANCE_ACTIVE_WINDOW_SECONDS
        ]
        if len(active_other) >= key_rec["max_instances"]:
            return 403, {
                "valid": False,
                "status": "instance_limit",
                "reason": f"Instance limit ({key_rec['max_instances']}) reached for this license key.",
            }

        self.db.upsert_license_instance(
            instance_id=inst_id,
            license_id=key_rec["id"],
            bot_user_id=bot_user_id,
            bot_username=bot_username[:100],
            bot_version=bot_version[:40],
            host_label=host_label[:100],
            last_ip=remote_ip[:64],
            now=now,
        )
        self.db.touch_license_key_last_used(key_rec["id"], now=now)
        self.db.add_license_audit(
            actor=f"instance:{inst_id[:8]}",
            action="instance_validated",
            license_id=key_rec["id"],
            details={"bot_username": bot_username, "bot_version": bot_version},
            now=now,
        )

        return 200, {
            "valid": True,
            "status": "active",
            "license_id": key_rec["id"],
            "key_prefix": key_rec["key_prefix"],
            "label": key_rec["label"],
            "max_guilds": key_rec["max_guilds"],
            "max_instances": key_rec["max_instances"],
            "expires_at": key_rec["expires_at"],
            "key_features": normalize_features(key_rec["features"]),
            "guild_policies": self._build_guild_policies(key_rec),
        }

    def process_heartbeat(
        self,
        raw_key: str,
        payload: dict[str, Any],
        *,
        remote_ip: str = "",
    ) -> tuple[int, dict[str, Any]]:
        cleaned = raw_key.strip()
        if not cleaned:
            return 401, {"valid": False, "status": "invalid", "reason": "Missing license key."}

        key_rec = self.db.get_license_key_by_hash(hash_license_key(cleaned))
        if key_rec is None:
            return 401, {"valid": False, "status": "invalid", "reason": "Invalid license key."}
        if key_rec["status"] != "active":
            return 403, {
                "valid": False,
                "status": key_rec["status"],
                "reason": f"License key is {key_rec['status']}.",
            }
        if is_key_expired(key_rec):
            return 403, {
                "valid": False,
                "status": "expired",
                "reason": "License key has expired.",
            }
        if key_rec["key_type"] not in ("self_hosted", "both"):
            return 403, {
                "valid": False,
                "status": "wrong_type",
                "reason": "License key is not valid for self-hosted instances.",
            }

        now = time.time()
        inst_id = str(payload.get("instance_id") or "").strip()[:80] or uuid.uuid4().hex
        bot_user_id = (
            str(payload["bot_user_id"]) if payload.get("bot_user_id") is not None else None
        )
        bot_username = str(payload.get("bot_username") or "")[:100]
        bot_version = str(payload.get("bot_version") or "")[:40]
        host_label = str(payload.get("host_label") or "")[:100]
        uptime_seconds = float(payload.get("uptime_seconds") or 0.0)
        guilds_raw = payload.get("guilds")
        guilds_list = guilds_raw if isinstance(guilds_raw, list) else []

        self.db.upsert_license_instance(
            instance_id=inst_id,
            license_id=key_rec["id"],
            bot_user_id=bot_user_id,
            bot_username=bot_username,
            bot_version=bot_version,
            host_label=host_label,
            last_ip=remote_ip[:64],
            guild_count=len(guilds_list),
            uptime_seconds=uptime_seconds,
            now=now,
        )
        self.db.touch_license_key_last_used(key_rec["id"], now=now)

        reported_guild_ids: list[str] = []
        applied_revs = payload.get("applied_revisions")
        applied_map = applied_revs if isinstance(applied_revs, dict) else {}

        for entry in guilds_list:
            if not isinstance(entry, dict):
                continue
            gid = str(entry.get("guild_id") or "").strip()
            if not gid.isdigit():
                continue
            reported_guild_ids.append(gid)
            g_name = str(entry.get("guild_name") or "")[:120]
            try:
                m_count = max(0, int(entry.get("member_count") or 0))
            except (TypeError, ValueError):
                m_count = 0
            icon_url = str(entry["icon_url"])[:300] if entry.get("icon_url") else None

            existing = self.db.get_license_guild(gid)
            if existing is not None and existing["license_id"] != key_rec["id"]:
                # Bound to a different key; don't silently hijack
                continue
            if existing is None:
                if self.db.count_license_guilds(key_rec["id"]) >= key_rec["max_guilds"]:
                    continue
                self.db.add_license_audit(
                    actor=f"instance:{inst_id[:8]}",
                    action="guild_registered_self_hosted",
                    license_id=key_rec["id"],
                    guild_id=gid,
                    details={"guild_name": g_name},
                    now=now,
                )

            self.db.upsert_license_guild(
                guild_id=gid,
                license_id=key_rec["id"],
                mode="self_hosted",
                instance_id=inst_id,
                guild_name=g_name,
                member_count=m_count,
                icon_url=icon_url,
                now=now,
            )

            # Acknowledge any applied remote config revision first
            raw_applied_rev = applied_map.get(gid)
            if isinstance(raw_applied_rev, int) and raw_applied_rev > 0:
                self.db.mark_license_guild_override_applied(gid, raw_applied_rev)

            # Save snapshot only if no pending remote override is waiting to be delivered
            cfg_data = entry.get("config")
            if isinstance(cfg_data, dict):
                snap = self.db.get_license_guild_snapshot(gid)
                if snap is None or not snap["pending_override_ciphertext"]:
                    normalized_cfg = GuildConfig.from_dict(cfg_data, cipher=None).to_dict(
                        cipher=None
                    )
                    self.db.upsert_license_guild_snapshot(
                        guild_id=gid,
                        license_id=key_rec["id"],
                        config_ciphertext=self._encrypt_config_dict(normalized_cfg),
                        now=now,
                    )

        # Ingest command usage deltas
        usage_raw = payload.get("usage_delta")
        if isinstance(usage_raw, dict):
            day = utc_day_str(now)
            for gid, cmd_map in usage_raw.items():
                if not isinstance(cmd_map, dict):
                    continue
                cleaned_counts: dict[str, int] = {}
                for cmd_name, cnt in cmd_map.items():
                    if isinstance(cmd_name, str) and isinstance(cnt, int) and cnt > 0:
                        cleaned_counts[cmd_name[:80]] = min(cnt, 100_000)
                if cleaned_counts:
                    self.db.increment_license_usage_batch(
                        day_utc=day,
                        license_id=key_rec["id"],
                        guild_id=str(gid),
                        counts=cleaned_counts,
                    )

        return 200, {
            "valid": True,
            "status": "active",
            "license_id": key_rec["id"],
            "key_prefix": key_rec["key_prefix"],
            "label": key_rec["label"],
            "max_guilds": key_rec["max_guilds"],
            "expires_at": key_rec["expires_at"],
            "key_features": normalize_features(key_rec["features"]),
            "guild_policies": self._build_guild_policies(key_rec, reported_guild_ids),
        }

    # ---- Usage & analytics helpers ----

    def record_hosted_usage(
        self, license_id: str | None, guild_id: int | str, command_name: str
    ) -> None:
        lid = license_id or "exempt"
        self.db.increment_license_usage_batch(
            day_utc=utc_day_str(),
            license_id=lid,
            guild_id=str(guild_id),
            counts={command_name[:80]: 1},
        )
        if license_id:
            self.db.touch_license_key_last_used(license_id)

    def get_usage_summary(
        self,
        *,
        license_id: str | None = None,
        guild_id: str | int | None = None,
    ) -> dict[str, Any]:
        today = utc_day_str()
        day_7 = utc_day_ago(6)
        return {
            "today": self.db.get_license_usage_totals(
                license_id=license_id, guild_id=guild_id, since_day_utc=today
            ),
            "last_7d": self.db.get_license_usage_totals(
                license_id=license_id, guild_id=guild_id, since_day_utc=day_7
            ),
            "all_time": self.db.get_license_usage_totals(
                license_id=license_id, guild_id=guild_id
            ),
            "top_commands": self.db.get_license_usage_by_command(
                license_id=license_id, guild_id=guild_id, limit=15
            ),
        }


# ---------------------------------------------------------------------------
# Self-Hosted Client (runs when LICENSE_SERVER_MODE=0)
# ---------------------------------------------------------------------------


class LicenseClient:
    """Phone-home license client for self-hosted bot instances."""

    def __init__(
        self,
        bot: ErlcBot,
        *,
        license_key: str | None = None,
        server_url: str | None = None,
        grace_seconds: float | None = None,
    ) -> None:
        self.bot = bot
        self.license_key = (
            license_key if license_key is not None else os.getenv("BOT_LICENSE_KEY", "")
        ).strip()
        raw_url = (
            server_url
            if server_url is not None
            else os.getenv("LICENSE_SERVER_URL", DEFAULT_LICENSE_SERVER_URL)
        ).strip().rstrip("/")
        self.server_url = raw_url or DEFAULT_LICENSE_SERVER_URL
        self.grace_seconds = (
            grace_seconds
            if grace_seconds is not None
            else float(os.getenv("LICENSE_GRACE_SECONDS", str(DEFAULT_LICENSE_GRACE_SECONDS)))
        )

        self._started_at = time.time()
        self._instance_id: str | None = None
        self._session: aiohttp.ClientSession | None = None

        self.validated: bool = False
        self.status: str = "unvalidated"
        self.block_reason: str = ""
        self.key_prefix: str = ""
        self.label: str = ""
        self.max_guilds: int = 1
        self.expires_at: float | None = None
        self.key_features: dict[str, bool] = default_features()
        self.guild_policies: dict[str, dict[str, Any]] = {}
        self.last_ok_at: float = 0.0
        self.applied_revisions: dict[str, int] = {}
        self._pending_usage: dict[str, dict[str, int]] = defaultdict(
            lambda: defaultdict(int)
        )

    def _get_or_create_instance_id(self) -> str:
        if self._instance_id:
            return self._instance_id
        existing = self.bot.db.get_meta("license_instance_id")
        if existing:
            self._instance_id = existing
            return existing
        new_id = uuid.uuid4().hex
        self.bot.db.set_meta("license_instance_id", new_id)
        self._instance_id = new_id
        return new_id

    async def _http(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=15)
            )
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    def _apply_server_response(self, data: dict[str, Any]) -> None:
        self.validated = True
        self.status = str(data.get("status") or "active")
        self.block_reason = ""
        self.key_prefix = str(data.get("key_prefix") or self.key_prefix)
        self.label = str(data.get("label") or self.label)
        self.max_guilds = max(1, int(data.get("max_guilds") or self.max_guilds))
        self.expires_at = data.get("expires_at")
        self.key_features = normalize_features(data.get("key_features"))
        policies = data.get("guild_policies")
        if isinstance(policies, dict):
            self.guild_policies = policies
        self.last_ok_at = time.time()

    async def startup_validate(self) -> None:
        if not self.license_key:
            raise LicenseValidationError(
                "BOT_LICENSE_KEY is required in .env to run a self-hosted instance. "
                "Obtain a key from the bot owner."
            )
        allow_http = os.getenv("LICENSE_ALLOW_INSECURE_HTTP", "").strip() == "1"
        if not allow_http and not is_https_or_local(self.server_url):
            raise LicenseValidationError(
                f"LICENSE_SERVER_URL ({self.server_url}) must use HTTPS for non-localhost endpoints."
            )

        inst_id = await self.bot.db.run(self._get_or_create_instance_id)
        payload = {
            "license_key": self.license_key,
            "instance_id": inst_id,
            "bot_version": __version__,
            "host_label": platform.node()[:100],
        }
        try:
            session = await self._http()
            async with session.post(
                f"{self.server_url}/api/license/validate", json=payload
            ) as resp:
                try:
                    data = await resp.json()
                except Exception:
                    data = {}
                if resp.status == 200 and data.get("valid"):
                    self._apply_server_response(data)
                    logger.info(
                        "License validated (%s, max_guilds=%d).",
                        self.key_prefix or "active",
                        self.max_guilds,
                    )
                    return
                reason = str(data.get("reason") or f"HTTP {resp.status}")
                self.status = str(data.get("status") or "invalid")
                self.block_reason = reason
                raise LicenseValidationError(f"License validation failed: {reason}")
        except LicenseValidationError:
            raise
        except Exception as exc:
            raise LicenseValidationError(
                f"Could not reach license server at {self.server_url}: {exc}"
            ) from exc

    async def heartbeat(self) -> bool:
        """Sync guilds, full GuildConfig snapshots, and usage deltas; apply remote controls."""
        if not self.license_key:
            return False

        inst_id = await self.bot.db.run(self._get_or_create_instance_id)
        guilds_payload: list[dict[str, Any]] = []
        for guild in list(self.bot.guilds):
            cfg = self.bot.config_store.get(guild.id)
            icon = getattr(guild, "icon", None)
            icon_url = str(icon.url) if icon is not None and hasattr(icon, "url") else None
            guilds_payload.append(
                {
                    "guild_id": str(guild.id),
                    "guild_name": str(getattr(guild, "name", "")),
                    "member_count": int(getattr(guild, "member_count", 0) or 0),
                    "icon_url": icon_url,
                    "config": cfg.to_dict(cipher=None) if cfg is not None else {},
                }
            )

        # Snapshot and clear usage deltas atomically (restore on transient failure)
        usage_snapshot: dict[str, dict[str, int]] = {
            gid: dict(cmds) for gid, cmds in self._pending_usage.items() if cmds
        }
        self._pending_usage.clear()

        bot_user = getattr(self.bot, "user", None)
        payload = {
            "license_key": self.license_key,
            "instance_id": inst_id,
            "bot_user_id": str(bot_user.id) if bot_user is not None else None,
            "bot_username": str(bot_user) if bot_user is not None else "",
            "bot_version": __version__,
            "host_label": platform.node()[:100],
            "uptime_seconds": round(time.time() - self._started_at, 1),
            "guilds": guilds_payload,
            "usage_delta": usage_snapshot,
            "applied_revisions": dict(self.applied_revisions),
        }

        try:
            session = await self._http()
            async with session.post(
                f"{self.server_url}/api/license/heartbeat", json=payload
            ) as resp:
                try:
                    data = await resp.json()
                except Exception:
                    data = {}

                if resp.status == 200 and data.get("valid"):
                    self._apply_server_response(data)
                    await self._apply_guild_directives()
                    return True

                if resp.status in (401, 403):
                    self.status = str(data.get("status") or "revoked")
                    self.block_reason = str(
                        data.get("reason") or f"License {self.status}."
                    )
                    logger.error(
                        "License server rejected heartbeat (%s): %s",
                        self.status,
                        self.block_reason,
                    )
                    if self.status in ("revoked", "invalid"):
                        await self.bot.close()
                    return False

                # Transient 5xx: restore usage deltas and rely on grace window
                self._restore_usage(usage_snapshot)
                logger.warning(
                    "License heartbeat received HTTP %s; using cached policy during grace window.",
                    resp.status,
                )
                return False
        except Exception as exc:
            self._restore_usage(usage_snapshot)
            logger.warning(
                "License heartbeat failed (%s); using cached policy during grace window.",
                exc,
            )
            return False

    def _restore_usage(self, snapshot: dict[str, dict[str, int]]) -> None:
        for gid, cmds in snapshot.items():
            for cmd_name, cnt in cmds.items():
                self._pending_usage[gid][cmd_name] += cnt

    async def _apply_guild_directives(self) -> None:
        guilds_by_id = {str(g.id): g for g in list(self.bot.guilds)}
        for gid, policy in list(self.guild_policies.items()):
            if not isinstance(policy, dict):
                continue

            # 1. Apply remote GuildConfig override if newer than last applied
            override = policy.get("config_override")
            rev = int(policy.get("override_revision") or 0)
            if isinstance(override, dict) and rev > self.applied_revisions.get(gid, 0):
                try:
                    gid_int = int(gid)
                    new_cfg = GuildConfig.from_dict(override, cipher=None)
                    await self.bot.config_store.set_async(gid_int, new_cfg)
                    self.applied_revisions[gid] = rev
                    logger.info(
                        "Applied remote GuildConfig override rev #%d for guild %s.",
                        rev,
                        gid,
                    )
                except Exception as exc:
                    logger.warning(
                        "Failed applying remote GuildConfig override for guild %s: %s",
                        gid,
                        exc,
                    )

            # 2. Honor force_leave directive
            if policy.get("force_leave") and gid in guilds_by_id:
                guild_obj = guilds_by_id[gid]
                try:
                    logger.warning(
                        "Leaving guild %s (%s) per license server force_leave directive.",
                        gid,
                        getattr(guild_obj, "name", ""),
                    )
                    await guild_obj.leave()
                except Exception as exc:
                    logger.warning("Failed leaving guild %s: %s", gid, exc)

    def record_usage(self, guild_id: int | str, command_name: str) -> None:
        self._pending_usage[str(guild_id)][command_name[:80]] += 1

    def check_guild_access(
        self, guild_id: int | str, *, feature: str | None = None
    ) -> AccessDecision:
        if self.status in ("revoked", "invalid", "suspended", "expired", "wrong_type"):
            return AccessDecision(
                allowed=False,
                reason=f"⛔ {self.block_reason or f'License is {self.status}.'}",
            )
        if not self.validated:
            return AccessDecision(
                allowed=False,
                reason="🔑 Bot license has not been validated yet.",
            )
        if self.last_ok_at > 0 and (time.time() - self.last_ok_at) > self.grace_seconds:
            return AccessDecision(
                allowed=False,
                reason=f"{em('nowifi', '⚠️')} License server unreachable past grace period. Please verify connectivity.",
            )

        gid = str(guild_id)
        policy = self.guild_policies.get(gid)
        if policy is not None:
            if not policy.get("allowed", True) or not policy.get("enabled", True):
                return AccessDecision(
                    allowed=False,
                    reason=f"⏸️ {policy.get('reason') or 'Bot access is suspended for this server.'}",
                )
            features = normalize_features(policy.get("features"))
        else:
            # Guild joined between heartbeats; enforce max_guilds optimistically
            if len(self.bot.guilds) > self.max_guilds:
                return AccessDecision(
                    allowed=False,
                    reason=f"🔑 Server limit ({self.max_guilds}) reached for this license key.",
                )
            features = self.key_features

        if feature is not None and not features.get(feature, True):
            label = FEATURE_LABELS.get(feature, feature)
            return AccessDecision(
                allowed=False,
                reason=f"🚫 **{label}** is disabled for this server.",
            )
        return AccessDecision(allowed=True)


# ---------------------------------------------------------------------------
# Unified Facade attached to ErlcBot as bot.license
# ---------------------------------------------------------------------------


def resolve_license_mode(explicit_mode: str | None = None) -> str:
    if explicit_mode is not None:
        if explicit_mode not in ("server", "client", "disabled"):
            raise ValueError(f"Unsupported license_mode: {explicit_mode}")
        return explicit_mode
    if os.getenv("PYTEST_CURRENT_TEST"):
        return "disabled"
    if os.getenv("LICENSE_SERVER_MODE", "0").strip() == "1":
        return "server"
    return "client"


class LicenseGate:
    """Single runtime entry point for hosted server mode, self-hosted client mode, or tests."""

    def __init__(
        self,
        bot: ErlcBot,
        *,
        mode: str | None = None,
        owner_ids: set[int] | None = None,
        exempt_guild_ids: set[int] | None = None,
        license_key: str | None = None,
        server_url: str | None = None,
    ) -> None:
        self.bot = bot
        self.mode = resolve_license_mode(mode)
        self.owner_ids: set[int] = (
            set(owner_ids)
            if owner_ids is not None
            else parse_id_set(os.getenv("BOT_OWNER_IDS", ""))
        )
        self.exempt_guild_ids: set[int] = (
            set(exempt_guild_ids)
            if exempt_guild_ids is not None
            else parse_id_set(os.getenv("LICENSE_EXEMPT_GUILD_IDS", ""))
        )
        self.authority: LicenseAuthority | None = None
        self.client: LicenseClient | None = None

        if self.mode == "server":
            self.authority = LicenseAuthority(bot.db, cipher=bot.config_store.cipher)
        elif self.mode == "client":
            self.client = LicenseClient(
                bot, license_key=license_key, server_url=server_url
            )

    @property
    def is_server(self) -> bool:
        return self.mode == "server" and self.authority is not None

    @property
    def is_client(self) -> bool:
        return self.mode == "client" and self.client is not None

    @property
    def is_disabled(self) -> bool:
        return self.mode == "disabled"

    def is_owner(self, user_id: int | None) -> bool:
        if user_id is None:
            return False
        if user_id in self.owner_ids:
            return True
        app_owner = getattr(self.bot, "owner_id", None)
        if isinstance(app_owner, int) and user_id == app_owner:
            return True
        app_owners = getattr(self.bot, "owner_ids", None)
        if app_owners and user_id in app_owners:
            return True
        return False

    async def startup_validate(self) -> None:
        if self.is_server:
            assert self.authority is not None
            allow_unenc = (
                os.getenv("LICENSE_ALLOW_UNENCRYPTED_SNAPSHOTS", "").strip() == "1"
                or bool(os.getenv("PYTEST_CURRENT_TEST"))
            )
            if not allow_unenc and not self.authority.cipher.enabled:
                raise LicenseValidationError(
                    "CONFIG_ENCRYPTION_KEY must be set in .env when LICENSE_SERVER_MODE=1 "
                    "so synced GuildConfig ER:LC credentials are encrypted at rest."
                )
            return
        if self.is_client:
            assert self.client is not None
            await self.client.startup_validate()

    async def heartbeat(self) -> None:
        if self.is_client:
            assert self.client is not None
            await self.client.heartbeat()
        elif self.is_server:
            await self.sync_hosted_guilds()

    async def sync_hosted_guilds(self) -> None:
        if not self.is_server:
            return
        assert self.authority is not None
        for guild in list(self.bot.guilds):
            cfg = self.bot.config_store.get(guild.id)
            icon = getattr(guild, "icon", None)
            icon_url = str(icon.url) if icon is not None and hasattr(icon, "url") else None
            await self.bot.db.run(
                self.authority.sync_hosted_guild_snapshot,
                guild.id,
                cfg,
                guild_name=str(getattr(guild, "name", "")),
                member_count=int(getattr(guild, "member_count", 0) or 0),
                icon_url=icon_url,
            )

    def check_guild_access(
        self, guild_id: int | None, *, feature: str | None = None
    ) -> AccessDecision:
        if self.is_disabled or guild_id is None:
            return AccessDecision(allowed=True)
        if self.is_server:
            assert self.authority is not None
            return self.authority.check_hosted_guild_access(
                guild_id, feature=feature, exempt_guild_ids=self.exempt_guild_ids
            )
        if self.is_client:
            assert self.client is not None
            return self.client.check_guild_access(guild_id, feature=feature)
        return AccessDecision(allowed=True)

    def record_usage(
        self,
        guild_id: int | None,
        command_name: str,
        *,
        license_id: str | None = None,
    ) -> None:
        if self.is_disabled or guild_id is None or not command_name:
            return
        if self.is_server:
            assert self.authority is not None
            lid = license_id
            if lid is None:
                rec = self.bot.db.get_license_guild(str(guild_id))
                lid = rec["license_id"] if rec is not None else None
            self.authority.record_hosted_usage(lid, guild_id, command_name)
        elif self.is_client:
            assert self.client is not None
            self.client.record_usage(guild_id, command_name)

    async def activate_guild(
        self, raw_key: str, guild: discord.Guild, *, actor: str
    ) -> tuple[bool, str]:
        if not self.is_server:
            return (
                False,
                "This bot is running in self-hosted mode. Configure `BOT_LICENSE_KEY` in `.env` instead.",
            )
        assert self.authority is not None
        icon = getattr(guild, "icon", None)
        icon_url = str(icon.url) if icon is not None and hasattr(icon, "url") else None
        ok, msg, _ = await self.bot.db.run(
            self.authority.bind_guild_by_raw_key,
            raw_key,
            guild_id=guild.id,
            guild_name=str(getattr(guild, "name", "")),
            member_count=int(getattr(guild, "member_count", 0) or 0),
            icon_url=icon_url,
            mode="hosted",
            actor=actor,
        )
        if ok:
            cfg = self.bot.config_store.get(guild.id)
            await self.bot.db.run(
                self.authority.sync_hosted_guild_snapshot,
                guild.id,
                cfg,
                guild_name=str(getattr(guild, "name", "")),
                member_count=int(getattr(guild, "member_count", 0) or 0),
                icon_url=icon_url,
            )
        return ok, msg

    def can_run_setup(self, guild_id: int | None) -> bool:
        """Allow unactivated hosted servers to run ``/setup`` so setup can auto-activate them.

        Owner-revoked, suspended, or disabled guilds remain blocked.
        """
        if self.is_disabled or guild_id is None:
            return True
        if guild_id in self.exempt_guild_ids:
            return True
        if self.is_server:
            existing = self.bot.db.get_license_guild(str(guild_id))
            if existing is None:
                return True
        return self.check_guild_access(guild_id).allowed

    async def auto_activate_guild_on_setup(
        self, guild: discord.Guild, *, actor_user_id: int = 0
    ) -> dict[str, Any] | None:
        """Auto-generate a hosted license key and activate ``guild`` when web ``/setup`` completes."""
        if not self.is_server or guild.id in self.exempt_guild_ids:
            return None
        assert self.authority is not None
        icon = getattr(guild, "icon", None)
        icon_url = str(icon.url) if icon is not None and hasattr(icon, "url") else None
        guild_name = str(getattr(guild, "name", ""))
        member_count = int(getattr(guild, "member_count", 0) or 0)
        newly_created, key_rec, raw_key = await self.bot.db.run(
            self.authority.auto_provision_hosted_guild,
            guild_id=guild.id,
            guild_name=guild_name,
            member_count=member_count,
            icon_url=icon_url,
            actor_user_id=actor_user_id,
        )
        if not newly_created or key_rec is None or raw_key is None:
            return None
        cfg = self.bot.config_store.get(guild.id)
        await self.bot.db.run(
            self.authority.sync_hosted_guild_snapshot,
            guild.id,
            cfg,
            guild_name=guild_name,
            member_count=member_count,
            icon_url=icon_url,
        )
        return {
            "auto_activated": True,
            "key": raw_key,
            "key_prefix": key_rec["key_prefix"],
            "label": key_rec["label"],
        }

    async def handle_guild_remove(self, guild_id: int) -> bool:
        """Clean up an auto-generated license key when a server removes the bot."""
        if not self.is_server or self.authority is None:
            return False
        return await self.bot.db.run(
            self.authority.cleanup_auto_license_on_guild_remove,
            guild_id,
        )

    def get_guild_status_summary(self, guild_id: int) -> dict[str, Any]:
        if self.is_disabled:
            return {
                "mode": "disabled",
                "active": True,
                "label": "Licensing Disabled",
                "key_prefix": None,
                "expires_at": None,
                "features": default_features(),
            }
        if self.is_server:
            assert self.authority is not None
            if guild_id in self.exempt_guild_ids:
                return {
                    "mode": "hosted",
                    "active": True,
                    "label": "Owner Exempt Server",
                    "key_prefix": "EXEMPT",
                    "expires_at": None,
                    "features": default_features(),
                }
            guild_rec = self.bot.db.get_license_guild(str(guild_id))
            if guild_rec is None:
                return {
                    "mode": "hosted",
                    "active": False,
                    "label": "Not Activated",
                    "key_prefix": None,
                    "expires_at": None,
                    "features": {f: False for f in ALL_FEATURES},
                }
            key_rec = self.bot.db.get_license_key_by_id(guild_rec["license_id"])
            if key_rec is None:
                return {
                    "mode": "hosted",
                    "active": False,
                    "label": "Key Removed",
                    "key_prefix": None,
                    "expires_at": None,
                    "features": {f: False for f in ALL_FEATURES},
                }
            decision = self.check_guild_access(guild_id)
            return {
                "mode": "hosted",
                "active": decision.allowed,
                "status": key_rec["status"],
                "guild_enabled": guild_rec["enabled"],
                "label": key_rec["label"],
                "key_prefix": key_rec["key_prefix"],
                "expires_at": key_rec["expires_at"],
                "features": compute_effective_features(
                    key_rec["features"], guild_rec["feature_overrides"]
                ),
            }

        assert self.client is not None
        decision = self.check_guild_access(guild_id)
        policy = self.client.guild_policies.get(str(guild_id))
        features = (
            normalize_features(policy.get("features"))
            if isinstance(policy, dict)
            else dict(self.client.key_features)
        )
        return {
            "mode": "self_hosted",
            "active": decision.allowed,
            "status": self.client.status,
            "label": self.client.label or "Self-Hosted Key",
            "key_prefix": self.client.key_prefix or None,
            "expires_at": self.client.expires_at,
            "features": features,
        }

    async def close(self) -> None:
        if self.client is not None:
            await self.client.close()
