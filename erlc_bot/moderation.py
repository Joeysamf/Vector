"""Player Moderation Cases (/case, /modlog), Flagged Player Join Alerts, and Interactive Mod Call Claims."""

from __future__ import annotations

import hmac
import html
import logging
import re
import sqlite3
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode

import discord
from aiohttp import web
from discord import app_commands, ui

from erlc_bot.audit_log import record_audit_event
from erlc_bot.config import DEFAULT_EMBED_ACCENT_COLOUR, GuildConfig, resolve_embed_colour
from erlc_bot.emojis import em
from erlc_bot.permissions import is_erlc_admin, is_erlc_mod
from erlc_bot.utils import is_bot_owner, resolve_text_channel, safe_http_url
from erlc_bot.web_push import schedule_push_event

if TYPE_CHECKING:
    from erlc_bot.dashboard import TicketDashboardServer
    from erlc_bot.database import BotDatabase
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

VALID_CASE_ACTIONS: tuple[str, ...] = ("warn", "kick", "ban", "note")
CASE_ACTION_LABELS: dict[str, tuple[str, str]] = {
    "warn": ("⚠️", "Warning"),
    "kick": ("👢", "Kick"),
    "ban": ("🔨", "Ban"),
    "note": ("📝", "Note"),
}
_ROBLOX_NAME_RE = re.compile(r"^[A-Za-z0-9_]{1,32}$")
_MODCALL_CUSTOM_ID_RE = re.compile(r"^v6:modcall:(claim|unclaim|resolve):(\d+):(\d+)$")


def parse_erlc_player(raw: Any) -> tuple[str, str | None]:
    """Extract ``(username, roblox_id_or_none)`` from an ER:LC ``Name:ID`` string."""
    if not isinstance(raw, str) or not raw.strip():
        return "Unknown", None
    cleaned = raw.strip()
    if ":" in cleaned:
        name, uid = cleaned.rsplit(":", 1)
        return name.strip() or cleaned, (uid.strip() if uid.strip().isdigit() else None)
    return cleaned, None


def format_response_seconds(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "—"
    sec = int(round(seconds))
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    if m < 60:
        return f"{m}m {s}s"
    h, m = divmod(m, 60)
    return f"{h}h {m}m"


def init_moderation_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS player_mod_cases (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            case_number INTEGER NOT NULL,
            target_username TEXT NOT NULL,
            target_roblox_id TEXT NULL,
            action_type TEXT NOT NULL,
            reason TEXT NOT NULL,
            evidence_url TEXT NULL,
            moderator_id TEXT NOT NULL,
            moderator_name TEXT NOT NULL,
            flagged INTEGER NOT NULL DEFAULT 0,
            voided_at REAL NULL,
            voided_by TEXT NULL,
            void_reason TEXT NULL,
            created_at REAL NOT NULL,
            UNIQUE(guild_id, case_number)
        );
        CREATE INDEX IF NOT EXISTS idx_player_cases_guild_user
            ON player_mod_cases(guild_id, target_username COLLATE NOCASE);
        CREATE INDEX IF NOT EXISTS idx_player_cases_guild_flagged
            ON player_mod_cases(guild_id, flagged, voided_at);

        CREATE TABLE IF NOT EXISTS mod_call_claims (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            entry_key TEXT NOT NULL,
            caller_raw TEXT NOT NULL,
            caller_username TEXT NOT NULL,
            called_at REAL NOT NULL,
            channel_id INTEGER NULL,
            message_id INTEGER NULL,
            status TEXT NOT NULL DEFAULT 'open',
            claimed_by_id INTEGER NULL,
            claimed_by_name TEXT NULL,
            claimed_at REAL NULL,
            response_seconds REAL NULL,
            resolved_by_id INTEGER NULL,
            resolved_by_name TEXT NULL,
            resolved_at REAL NULL,
            resolution_note TEXT NULL,
            created_at REAL NOT NULL,
            UNIQUE(guild_id, entry_key)
        );
        CREATE INDEX IF NOT EXISTS idx_mod_calls_guild_status
            ON mod_call_claims(guild_id, status, called_at DESC);
        CREATE INDEX IF NOT EXISTS idx_mod_calls_guild_claimer
            ON mod_call_claims(guild_id, claimed_by_id, claimed_at DESC);
        """
    )
    conn.commit()


class ModerationStore:
    """SQLite persistence for Player Moderation Cases and Mod Call Claims."""

    def __init__(self, db: BotDatabase) -> None:
        self.db = db
        with self.db._lock:
            init_moderation_tables(self.db._conn)

    # ------------------------------------------------------------------
    # Player Moderation Cases
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_case(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "guild_id": int(row["guild_id"]),
            "case_number": int(row["case_number"]),
            "target_username": str(row["target_username"]),
            "target_roblox_id": row["target_roblox_id"],
            "action_type": str(row["action_type"]),
            "reason": str(row["reason"]),
            "evidence_url": row["evidence_url"],
            "moderator_id": str(row["moderator_id"]),
            "moderator_name": str(row["moderator_name"]),
            "flagged": bool(row["flagged"]),
            "voided_at": row["voided_at"],
            "voided_by": row["voided_by"],
            "void_reason": row["void_reason"],
            "created_at": float(row["created_at"]),
        }

    def create_case(
        self,
        *,
        guild_id: int,
        target_username: str,
        action_type: str,
        reason: str,
        moderator_id: int | str,
        moderator_name: str,
        target_roblox_id: str | None = None,
        evidence_url: str | None = None,
        flagged: bool = False,
        created_at: float | None = None,
    ) -> dict[str, Any]:
        action = action_type.strip().lower()
        if action not in VALID_CASE_ACTIONS:
            raise ValueError(f"Unsupported case action: {action_type}")
        clean_target = target_username.strip()[:64]
        if not clean_target:
            raise ValueError("Target player username is required.")
        clean_reason = reason.strip()[:1000]
        if not clean_reason:
            raise ValueError("Reason is required.")
        clean_ev = safe_http_url(evidence_url) if evidence_url else None
        ts = float(created_at) if created_at is not None else time.time()

        with self.db._lock:
            row = self.db._conn.execute(
                "SELECT COALESCE(MAX(case_number), 0) AS max_num FROM player_mod_cases WHERE guild_id = ?",
                (int(guild_id),),
            ).fetchone()
            next_num = int(row["max_num"]) + 1 if row is not None else 1
            cur = self.db._conn.execute(
                """
                INSERT INTO player_mod_cases (
                    guild_id, case_number, target_username, target_roblox_id,
                    action_type, reason, evidence_url, moderator_id, moderator_name,
                    flagged, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(guild_id),
                    next_num,
                    clean_target,
                    (target_roblox_id.strip()[:32] if target_roblox_id else None),
                    action,
                    clean_reason,
                    clean_ev,
                    str(moderator_id),
                    moderator_name.strip()[:120] or str(moderator_id),
                    1 if flagged else 0,
                    ts,
                ),
            )
            self.db._conn.commit()
            created = self.db._conn.execute(
                "SELECT * FROM player_mod_cases WHERE id = ?", (int(cur.lastrowid or 0),)
            ).fetchone()
            assert created is not None
            return self._row_to_case(created)

    def get_case(self, guild_id: int, case_number: int) -> dict[str, Any] | None:
        with self.db._lock:
            row = self.db._conn.execute(
                "SELECT * FROM player_mod_cases WHERE guild_id = ? AND case_number = ?",
                (int(guild_id), int(case_number)),
            ).fetchone()
        return self._row_to_case(row) if row is not None else None

    def update_case(
        self,
        guild_id: int,
        case_number: int,
        *,
        reason: str | None = None,
        evidence_url: str | None = None,
        clear_evidence: bool = False,
        flagged: bool | None = None,
    ) -> dict[str, Any] | None:
        updates: list[str] = []
        params: list[Any] = []
        if reason is not None and reason.strip():
            updates.append("reason = ?")
            params.append(reason.strip()[:1000])
        if clear_evidence:
            updates.append("evidence_url = NULL")
        elif evidence_url is not None:
            clean_ev = safe_http_url(evidence_url)
            if clean_ev:
                updates.append("evidence_url = ?")
                params.append(clean_ev)
        if flagged is not None:
            updates.append("flagged = ?")
            params.append(1 if flagged else 0)
        if not updates:
            return self.get_case(guild_id, case_number)

        params.extend([int(guild_id), int(case_number)])
        with self.db._lock:
            self.db._conn.execute(
                f"UPDATE player_mod_cases SET {', '.join(updates)} WHERE guild_id = ? AND case_number = ?",
                params,
            )
            self.db._conn.commit()
        return self.get_case(guild_id, case_number)

    def void_case(
        self,
        guild_id: int,
        case_number: int,
        *,
        voided_by: str,
        void_reason: str = "",
    ) -> dict[str, Any] | None:
        with self.db._lock:
            self.db._conn.execute(
                """
                UPDATE player_mod_cases
                SET voided_at = ?, voided_by = ?, void_reason = ?, flagged = 0
                WHERE guild_id = ? AND case_number = ? AND voided_at IS NULL
                """,
                (
                    time.time(),
                    voided_by.strip()[:120],
                    void_reason.strip()[:500] or None,
                    int(guild_id),
                    int(case_number),
                ),
            )
            self.db._conn.commit()
        return self.get_case(guild_id, case_number)

    def list_cases(
        self,
        guild_id: int,
        *,
        player_query: str = "",
        action_type: str = "",
        flagged_only: bool = False,
        include_voided: bool = True,
        limit: int = 25,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        where: list[str] = ["guild_id = ?"]
        params: list[Any] = [int(guild_id)]

        clean_q = player_query.strip()
        if clean_q:
            if clean_q.lstrip("#").isdigit():
                where.append("(case_number = ? OR target_username LIKE ? ESCAPE '\\' OR COALESCE(target_roblox_id, '') = ?)")
                num = int(clean_q.lstrip("#"))
                esc = clean_q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                params.extend([num, f"%{esc}%", clean_q])
            else:
                esc = clean_q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                like = f"%{esc}%"
                where.append("(target_username LIKE ? ESCAPE '\\' OR reason LIKE ? ESCAPE '\\' OR moderator_name LIKE ? ESCAPE '\\')")
                params.extend([like, like, like])

        clean_act = action_type.strip().lower()
        if clean_act in VALID_CASE_ACTIONS:
            where.append("action_type = ?")
            params.append(clean_act)

        if flagged_only:
            where.append("flagged = 1 AND voided_at IS NULL")
        elif not include_voided:
            where.append("voided_at IS NULL")

        where_sql = " AND ".join(where)
        with self.db._lock:
            total_row = self.db._conn.execute(
                f"SELECT COUNT(*) AS cnt FROM player_mod_cases WHERE {where_sql}",
                params,
            ).fetchone()
            total = int(total_row["cnt"]) if total_row is not None else 0
            rows = self.db._conn.execute(
                f"""
                SELECT * FROM player_mod_cases
                WHERE {where_sql}
                ORDER BY case_number DESC
                LIMIT ? OFFSET ?
                """,
                [*params, max(1, min(int(limit), 100)), max(0, int(offset))],
            ).fetchall()
        return [self._row_to_case(r) for r in rows], total

    def get_flagged_cases_for_player(
        self,
        guild_id: int,
        username: str,
        roblox_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clean_user = username.strip()
        if not clean_user and not roblox_id:
            return []
        with self.db._lock:
            if roblox_id:
                rows = self.db._conn.execute(
                    """
                    SELECT * FROM player_mod_cases
                    WHERE guild_id = ? AND flagged = 1 AND voided_at IS NULL
                      AND (lower(target_username) = lower(?) OR target_roblox_id = ?)
                    ORDER BY case_number DESC
                    LIMIT 10
                    """,
                    (int(guild_id), clean_user, roblox_id.strip()),
                ).fetchall()
            else:
                rows = self.db._conn.execute(
                    """
                    SELECT * FROM player_mod_cases
                    WHERE guild_id = ? AND flagged = 1 AND voided_at IS NULL
                      AND lower(target_username) = lower(?)
                    ORDER BY case_number DESC
                    LIMIT 10
                    """,
                    (int(guild_id), clean_user),
                ).fetchall()
        return [self._row_to_case(r) for r in rows]

    # ------------------------------------------------------------------
    # Interactive Mod Call Claims
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_modcall(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "guild_id": int(row["guild_id"]),
            "entry_key": str(row["entry_key"]),
            "caller_raw": str(row["caller_raw"]),
            "caller_username": str(row["caller_username"]),
            "called_at": float(row["called_at"]),
            "channel_id": row["channel_id"],
            "message_id": row["message_id"],
            "status": str(row["status"]),
            "claimed_by_id": row["claimed_by_id"],
            "claimed_by_name": row["claimed_by_name"],
            "claimed_at": row["claimed_at"],
            "response_seconds": row["response_seconds"],
            "resolved_by_id": row["resolved_by_id"],
            "resolved_by_name": row["resolved_by_name"],
            "resolved_at": row["resolved_at"],
            "resolution_note": row["resolution_note"],
            "created_at": float(row["created_at"]),
        }

    def record_mod_call(
        self,
        *,
        guild_id: int,
        entry_key: str,
        caller_raw: str,
        called_at: float,
        channel_id: int | None = None,
        message_id: int | None = None,
    ) -> dict[str, Any]:
        caller_name, _ = parse_erlc_player(caller_raw)
        now = time.time()
        with self.db._lock:
            existing = self.db._conn.execute(
                "SELECT * FROM mod_call_claims WHERE guild_id = ? AND entry_key = ?",
                (int(guild_id), entry_key),
            ).fetchone()
            if existing is not None:
                return self._row_to_modcall(existing)
            cur = self.db._conn.execute(
                """
                INSERT INTO mod_call_claims (
                    guild_id, entry_key, caller_raw, caller_username,
                    called_at, channel_id, message_id, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?)
                """,
                (
                    int(guild_id),
                    entry_key,
                    caller_raw or "Unknown",
                    caller_name,
                    float(called_at),
                    channel_id,
                    message_id,
                    now,
                ),
            )
            self.db._conn.commit()
            row = self.db._conn.execute(
                "SELECT * FROM mod_call_claims WHERE id = ?", (int(cur.lastrowid or 0),)
            ).fetchone()
            assert row is not None
            return self._row_to_modcall(row)

    def set_mod_call_message(self, call_id: int, channel_id: int, message_id: int) -> None:
        with self.db._lock:
            self.db._conn.execute(
                "UPDATE mod_call_claims SET channel_id = ?, message_id = ? WHERE id = ?",
                (int(channel_id), int(message_id), int(call_id)),
            )
            self.db._conn.commit()

    def get_mod_call(self, guild_id: int, call_id: int) -> dict[str, Any] | None:
        with self.db._lock:
            row = self.db._conn.execute(
                "SELECT * FROM mod_call_claims WHERE guild_id = ? AND id = ?",
                (int(guild_id), int(call_id)),
            ).fetchone()
        return self._row_to_modcall(row) if row is not None else None

    def claim_mod_call(
        self,
        guild_id: int,
        call_id: int,
        *,
        user_id: int,
        user_name: str,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        ts = float(now) if now is not None else time.time()
        with self.db._lock:
            row = self.db._conn.execute(
                "SELECT * FROM mod_call_claims WHERE guild_id = ? AND id = ?",
                (int(guild_id), int(call_id)),
            ).fetchone()
            if row is None or str(row["status"]) == "resolved":
                return self._row_to_modcall(row) if row is not None else None
            called_at = float(row["called_at"])
            resp_sec = max(0.0, ts - called_at) if called_at > 0 else 0.0
            self.db._conn.execute(
                """
                UPDATE mod_call_claims
                SET status = 'claimed',
                    claimed_by_id = ?,
                    claimed_by_name = ?,
                    claimed_at = ?,
                    response_seconds = COALESCE(response_seconds, ?)
                WHERE guild_id = ? AND id = ?
                """,
                (int(user_id), user_name[:120], ts, resp_sec, int(guild_id), int(call_id)),
            )
            self.db._conn.commit()
        return self.get_mod_call(guild_id, call_id)

    def unclaim_mod_call(self, guild_id: int, call_id: int) -> dict[str, Any] | None:
        with self.db._lock:
            self.db._conn.execute(
                """
                UPDATE mod_call_claims
                SET status = 'open', claimed_by_id = NULL, claimed_by_name = NULL, claimed_at = NULL
                WHERE guild_id = ? AND id = ? AND status = 'claimed'
                """,
                (int(guild_id), int(call_id)),
            )
            self.db._conn.commit()
        return self.get_mod_call(guild_id, call_id)

    def resolve_mod_call(
        self,
        guild_id: int,
        call_id: int,
        *,
        user_id: int,
        user_name: str,
        note: str = "",
        now: float | None = None,
    ) -> dict[str, Any] | None:
        ts = float(now) if now is not None else time.time()
        with self.db._lock:
            row = self.db._conn.execute(
                "SELECT * FROM mod_call_claims WHERE guild_id = ? AND id = ?",
                (int(guild_id), int(call_id)),
            ).fetchone()
            if row is None:
                return None
            claimed_by_id = row["claimed_by_id"] if row["claimed_by_id"] is not None else int(user_id)
            claimed_by_name = row["claimed_by_name"] or user_name[:120]
            claimed_at = row["claimed_at"] if row["claimed_at"] is not None else ts
            resp_sec = row["response_seconds"]
            if resp_sec is None:
                called_at = float(row["called_at"])
                resp_sec = max(0.0, ts - called_at) if called_at > 0 else 0.0
            self.db._conn.execute(
                """
                UPDATE mod_call_claims
                SET status = 'resolved',
                    claimed_by_id = ?,
                    claimed_by_name = ?,
                    claimed_at = ?,
                    response_seconds = ?,
                    resolved_by_id = ?,
                    resolved_by_name = ?,
                    resolved_at = ?,
                    resolution_note = ?
                WHERE guild_id = ? AND id = ?
                """,
                (
                    int(claimed_by_id),
                    str(claimed_by_name)[:120],
                    float(claimed_at),
                    float(resp_sec),
                    int(user_id),
                    user_name[:120],
                    ts,
                    note.strip()[:500] or None,
                    int(guild_id),
                    int(call_id),
                ),
            )
            self.db._conn.commit()
        return self.get_mod_call(guild_id, call_id)

    def list_mod_calls(
        self,
        guild_id: int,
        *,
        status: str = "",
        limit: int = 25,
    ) -> list[dict[str, Any]]:
        where = ["guild_id = ?"]
        params: list[Any] = [int(guild_id)]
        if status in {"open", "claimed", "resolved"}:
            where.append("status = ?")
            params.append(status)
        with self.db._lock:
            rows = self.db._conn.execute(
                f"""
                SELECT * FROM mod_call_claims
                WHERE {' AND '.join(where)}
                ORDER BY called_at DESC, id DESC
                LIMIT ?
                """,
                [*params, max(1, min(int(limit), 100))],
            ).fetchall()
        return [self._row_to_modcall(r) for r in rows]

    def get_staff_modcall_stats(
        self,
        guild_id: int,
        user_id: int,
        *,
        since_ts: float | None = None,
    ) -> dict[str, Any]:
        where = ["guild_id = ?", "claimed_by_id = ?"]
        params: list[Any] = [int(guild_id), int(user_id)]
        if since_ts is not None:
            where.append("claimed_at >= ?")
            params.append(float(since_ts))
        with self.db._lock:
            row = self.db._conn.execute(
                f"""
                SELECT
                    COUNT(*) AS claimed_count,
                    SUM(CASE WHEN status = 'resolved' THEN 1 ELSE 0 END) AS resolved_count,
                    AVG(response_seconds) AS avg_response_seconds
                FROM mod_call_claims
                WHERE {' AND '.join(where)}
                """,
                params,
            ).fetchone()
        return {
            "claimed": int(row["claimed_count"] or 0) if row is not None else 0,
            "resolved": int(row["resolved_count"] or 0) if row is not None else 0,
            "avg_response_seconds": (
                float(row["avg_response_seconds"])
                if row is not None and row["avg_response_seconds"] is not None
                else None
            ),
        }

    def get_guild_modcall_stats(
        self,
        guild_id: int,
        *,
        since_ts: float | None = None,
        limit: int = 5,
    ) -> dict[str, Any]:
        where = ["guild_id = ?"]
        params: list[Any] = [int(guild_id)]
        if since_ts is not None:
            where.append("called_at >= ?")
            params.append(float(since_ts))
        with self.db._lock:
            summary = self.db._conn.execute(
                f"""
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN status = 'resolved' THEN 1 ELSE 0 END) AS resolved,
                    AVG(response_seconds) AS avg_response_seconds
                FROM mod_call_claims
                WHERE {' AND '.join(where)}
                """,
                params,
            ).fetchone()
            leaders = self.db._conn.execute(
                f"""
                SELECT
                    claimed_by_id,
                    MAX(claimed_by_name) AS name,
                    COUNT(*) AS count,
                    AVG(response_seconds) AS avg_response_seconds
                FROM mod_call_claims
                WHERE {' AND '.join(where)} AND claimed_by_id IS NOT NULL
                GROUP BY claimed_by_id
                ORDER BY count DESC, avg_response_seconds ASC
                LIMIT ?
                """,
                [*params, max(1, min(int(limit), 20))],
            ).fetchall()
        return {
            "total": int(summary["total"] or 0) if summary is not None else 0,
            "resolved": int(summary["resolved"] or 0) if summary is not None else 0,
            "avg_response_seconds": (
                float(summary["avg_response_seconds"])
                if summary is not None and summary["avg_response_seconds"] is not None
                else None
            ),
            "top_responders": [
                {
                    "user_id": int(r["claimed_by_id"]),
                    "name": str(r["name"] or r["claimed_by_id"]),
                    "count": int(r["count"]),
                    "avg_response_seconds": (
                        float(r["avg_response_seconds"])
                        if r["avg_response_seconds"] is not None
                        else None
                    ),
                }
                for r in leaders
            ],
        }


_STORE_ATTR = "_moderation_store"


def get_moderation_store(bot_or_db: Any) -> ModerationStore:
    db = getattr(bot_or_db, "db", bot_or_db)
    existing = getattr(db, _STORE_ATTR, None)
    if isinstance(existing, ModerationStore):
        return existing
    store = ModerationStore(db)
    setattr(db, _STORE_ATTR, store)
    return store


# ---------------------------------------------------------------------------
# Discord Embeds & Interactive Mod Call Claim View
# ---------------------------------------------------------------------------


def build_case_embed(
    case: dict[str, Any],
    *,
    config: GuildConfig | None = None,
) -> discord.Embed:
    icon, label = CASE_ACTION_LABELS.get(case["action_type"], ("📋", case["action_type"].title()))
    voided = case.get("voided_at") is not None
    flag_tag = " • 🚩 Flagged" if case.get("flagged") and not voided else ""
    void_tag = " [VOIDED]" if voided else ""
    fallback_colour = (
        discord.Colour.dark_grey()
        if voided
        else (
            discord.Colour.red()
            if case["action_type"] == "ban"
            else (
                discord.Colour.orange()
                if case["action_type"] in {"kick", "warn"}
                else DEFAULT_EMBED_ACCENT_COLOUR
            )
        )
    )
    embed = discord.Embed(
        title=f"{icon} Case #{case['case_number']} — {label}{void_tag}",
        description=f"**Player:** `{case['target_username']}`"
        + (f" (`{case['target_roblox_id']}`)" if case.get("target_roblox_id") else "")
        + flag_tag,
        colour=resolve_embed_colour(config, fallback_colour),
        timestamp=datetime.fromtimestamp(float(case["created_at"]), tz=timezone.utc),
    )
    embed.add_field(name="Reason", value=case["reason"][:1000], inline=False)
    embed.add_field(name="Moderator", value=f"{case['moderator_name']} (`{case['moderator_id']}`)", inline=True)
    embed.add_field(name="Logged", value=f"<t:{int(case['created_at'])}:F>", inline=True)
    if case.get("evidence_url"):
        embed.add_field(name="Evidence", value=str(case["evidence_url"]), inline=False)
    if voided:
        void_txt = f"Voided by **{case.get('voided_by') or 'Staff'}** (<t:{int(case['voided_at'])}:R>)"
        if case.get("void_reason"):
            void_txt += f"\nNote: {case['void_reason']}"
        embed.add_field(name="Voided", value=void_txt, inline=False)
    return embed


def build_flagged_join_alert_embed(
    player_raw: str,
    flagged_cases: list[dict[str, Any]],
    *,
    config: GuildConfig | None = None,
) -> discord.Embed:
    uname, rbx_id = parse_erlc_player(player_raw)
    lines: list[str] = []
    for c in flagged_cases[:5]:
        icon, label = CASE_ACTION_LABELS.get(c["action_type"], ("📋", c["action_type"].title()))
        lines.append(
            f"• **Case #{c['case_number']}** ({icon} {label}) — {c['reason'][:140]}"
        )
    embed = discord.Embed(
        title="🚩 Flagged Player Joined ER:LC Server",
        description=(
            f"**{uname}**" + (f" (`{rbx_id}`)" if rbx_id else "")
            + f" just joined the server with **{len(flagged_cases)}** active flagged moderation case(s)."
        ),
        colour=resolve_embed_colour(config, discord.Colour.red()),
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(name="Active Flagged Cases", value="\n".join(lines)[:1024], inline=False)
    return embed


def build_mod_call_embed(
    call: dict[str, Any],
    *,
    config: GuildConfig | None = None,
) -> discord.Embed:
    status = str(call.get("status") or "open")
    called_ts = int(float(call.get("called_at") or time.time()))
    caller_name, caller_id = parse_erlc_player(call.get("caller_raw") or call.get("caller_username"))
    caller_disp = f"**{caller_name}** (`{caller_id}`)" if caller_id else f"**{caller_name}**"

    if status == "resolved":
        title = "✅ Mod Call — Resolved"
        fallback = discord.Colour.green()
    elif status == "claimed":
        title = "🛡️ Mod Call — Claimed"
        fallback = discord.Colour.blurple()
    else:
        title = "🚨 Mod Call"
        fallback = discord.Colour.gold()

    embed = discord.Embed(
        title=title,
        colour=resolve_embed_colour(config, fallback),
        timestamp=datetime.fromtimestamp(called_ts, tz=timezone.utc),
    )
    embed.add_field(name="Caller", value=caller_disp, inline=True)
    if call.get("claimed_by_id"):
        claimer_text = f"<@{call['claimed_by_id']}>"
        if call.get("response_seconds") is not None:
            claimer_text += f" ({format_response_seconds(call['response_seconds'])})"
    else:
        claimer_text = "Unclaimed"
    embed.add_field(name="Moderator", value=claimer_text, inline=True)
    embed.add_field(name="Called", value=f"<t:{called_ts}:F> (<t:{called_ts}:R>)", inline=False)
    if status == "resolved":
        res_by = f"<@{call['resolved_by_id']}>" if call.get("resolved_by_id") else (call.get("resolved_by_name") or "Staff")
        res_line = f"Resolved by {res_by}"
        if call.get("resolved_at"):
            res_line += f" <t:{int(float(call['resolved_at']))}:R>"
        if call.get("resolution_note"):
            res_line += f"\n**Note:** {call['resolution_note']}"
        embed.add_field(name="Resolution", value=res_line[:1024], inline=False)
    embed.set_footer(text=f"Mod Call #{call['id']}")
    return embed


class ModCallResolveModal(ui.Modal, title="Resolve Mod Call"):
    note: ui.TextInput[Any] = ui.TextInput(
        label="Resolution Note (optional)",
        placeholder="e.g., Handled RDM report, warned player.",
        required=False,
        max_length=400,
        style=discord.TextStyle.paragraph,
    )

    def __init__(self, bot: Any, guild_id: int, call_id: int) -> None:
        super().__init__()
        self.bot = bot
        self.guild_id = guild_id
        self.call_id = call_id

    async def on_submit(self, interaction: discord.Interaction) -> None:
        store = get_moderation_store(self.bot)
        updated = await self.bot.db.run(
            store.resolve_mod_call,
            self.guild_id,
            self.call_id,
            user_id=interaction.user.id,
            user_name=str(interaction.user),
            note=str(self.note.value or ""),
        )
        if updated is None:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Could not find Mod Call #{self.call_id}.",
                ephemeral=True,
            )
            return
        config = self.bot.config_store.get(self.guild_id) if hasattr(self.bot, "config_store") else None
        embed = build_mod_call_embed(updated, config=config)
        view = build_mod_call_view(self.guild_id, self.call_id, status="resolved")
        await record_audit_event(
            self.bot,
            self.guild_id,
            category="moderation",
            action="modcall.resolve",
            actor_id=interaction.user.id,
            actor_name=str(interaction.user),
            source="discord",
            target=updated["caller_username"],
            summary=f"Resolved Mod Call #{self.call_id} from {updated['caller_username']}",
            details={"note": updated.get("resolution_note"), "response_seconds": updated.get("response_seconds")},
        )
        await interaction.response.edit_message(embed=embed, view=view)


class ModCallActionButton(
    ui.DynamicItem[ui.Button[Any]],
    template=r"v6:modcall:(?P<action>claim|unclaim|resolve):(?P<guild_id>\d+):(?P<call_id>\d+)",
):
    def __init__(self, action: str, guild_id: int, call_id: int, *, disabled: bool = False) -> None:
        self.action = action
        self.guild_id = guild_id
        self.call_id = call_id
        label_map = {
            "claim": ("Claim Call", discord.ButtonStyle.primary, "🛡️"),
            "unclaim": ("Unclaim", discord.ButtonStyle.secondary, "↩️"),
            "resolve": ("Resolve", discord.ButtonStyle.success, "✅"),
        }
        label, style, emoji = label_map[action]
        super().__init__(
            ui.Button(
                label=label,
                style=style,
                emoji=emoji,
                disabled=disabled,
                custom_id=f"v6:modcall:{action}:{guild_id}:{call_id}",
            )
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: ui.Item[Any],
        match: re.Match[str],
    ) -> ModCallActionButton:
        return cls(
            match.group("action"),
            int(match.group("guild_id")),
            int(match.group("call_id")),
            disabled=bool(getattr(item, "disabled", False)),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: Any = interaction.client
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("This action can only be used in a server.", ephemeral=True)
            return
        config = bot.config_store.get(guild.id) if hasattr(bot, "config_store") else None
        if not (is_erlc_mod(interaction.user, config) or is_erlc_admin(interaction.user, config)):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only configured ER:LC staff can claim or resolve mod calls.",
                ephemeral=True,
            )
            return

        store = get_moderation_store(bot)
        current = await bot.db.run(store.get_mod_call, self.guild_id, self.call_id)
        if current is None:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Mod Call #{self.call_id} was not found.",
                ephemeral=True,
            )
            return
        if current["status"] == "resolved":
            await interaction.response.send_message(
                "This mod call is already resolved.", ephemeral=True
            )
            return

        if self.action == "resolve":
            await interaction.response.send_modal(
                ModCallResolveModal(bot, self.guild_id, self.call_id)
            )
            return

        if self.action == "claim":
            updated = await bot.db.run(
                store.claim_mod_call,
                self.guild_id,
                self.call_id,
                user_id=interaction.user.id,
                user_name=str(interaction.user),
            )
            if updated is not None:
                await record_audit_event(
                    bot,
                    self.guild_id,
                    category="moderation",
                    action="modcall.claim",
                    actor_id=interaction.user.id,
                    actor_name=str(interaction.user),
                    source="discord",
                    target=updated["caller_username"],
                    summary=f"Claimed Mod Call #{self.call_id} from {updated['caller_username']} ({format_response_seconds(updated.get('response_seconds'))})",
                )
        else:
            updated = await bot.db.run(store.unclaim_mod_call, self.guild_id, self.call_id)
            if updated is not None:
                await record_audit_event(
                    bot,
                    self.guild_id,
                    category="moderation",
                    action="modcall.unclaim",
                    actor_id=interaction.user.id,
                    actor_name=str(interaction.user),
                    source="discord",
                    target=updated["caller_username"],
                    summary=f"Unclaimed Mod Call #{self.call_id} from {updated['caller_username']}",
                )

        if updated is None:
            await interaction.response.send_message("Could not update mod call.", ephemeral=True)
            return

        embed = build_mod_call_embed(updated, config=config)
        view = build_mod_call_view(self.guild_id, self.call_id, status=updated["status"])
        await interaction.response.edit_message(embed=embed, view=view)


def build_mod_call_view(
    guild_id: int,
    call_id: int,
    *,
    status: str = "open",
) -> ui.View:
    view = ui.View(timeout=None)
    resolved = status == "resolved"
    claimed = status == "claimed"
    view.add_item(ModCallActionButton("claim", guild_id, call_id, disabled=(claimed or resolved)))
    if claimed and not resolved:
        view.add_item(ModCallActionButton("unclaim", guild_id, call_id, disabled=False))
    view.add_item(ModCallActionButton("resolve", guild_id, call_id, disabled=resolved))
    return view


MODERATION_DYNAMIC_ITEMS: tuple[type[ui.DynamicItem[Any]], ...] = (ModCallActionButton,)


# ---------------------------------------------------------------------------
# Slash Commands (/case & /modlog)
# ---------------------------------------------------------------------------


def register_moderation_commands(bot: ErlcBot) -> None:
    """Register `/case` group and `/modlog` command on ``bot.tree``."""

    case_group = app_commands.Group(
        name="case",
        description="Manage ER:LC player moderation cases (warn, kick, ban, note)",
        guild_only=True,
    )

    def _check_mod(interaction: discord.Interaction) -> tuple[discord.Guild, GuildConfig | None] | None:
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            return None
        cfg = bot.config_store.get(guild.id)
        if not (is_erlc_mod(interaction.user, cfg) or is_erlc_admin(interaction.user, cfg)):
            return None
        return guild, cfg

    @case_group.command(name="create", description="Log a numbered player moderation case")
    @app_commands.describe(
        player="Roblox username (e.g. OfficerJoe)",
        action="Punishment / record type",
        reason="Reason (e.g. RDM, VDM, FRP)",
        evidence="Optional screenshot or evidence attachment",
        evidence_url="Optional evidence link (https://...)",
        flag_on_join="Alert staff automatically when this player joins the ER:LC server",
        execute_ingame="Also run :kick or :ban in-game if credentials are configured",
    )
    @app_commands.choices(
        action=[
            app_commands.Choice(name="Warning", value="warn"),
            app_commands.Choice(name="Kick", value="kick"),
            app_commands.Choice(name="Ban", value="ban"),
            app_commands.Choice(name="Note", value="note"),
        ]
    )
    async def case_create(
        interaction: discord.Interaction,
        player: str,
        action: app_commands.Choice[str],
        reason: str,
        evidence: discord.Attachment | None = None,
        evidence_url: str | None = None,
        flag_on_join: bool = False,
        execute_ingame: bool = False,
    ) -> None:
        checked = _check_mod(interaction)
        if checked is None:
            await interaction.response.send_message(
                f"{em('failure', '❌')} You need ER:LC Mod or Admin permissions to log cases.",
                ephemeral=True,
            )
            return
        guild, cfg = checked
        resolved_ev = (evidence.url if evidence is not None else None) or evidence_url
        if resolved_ev and not safe_http_url(resolved_ev):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Evidence URL must be a valid `http://` or `https://` link.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=False)
        store = get_moderation_store(bot)
        case = await bot.db.run(
            store.create_case,
            guild_id=guild.id,
            target_username=player.strip(),
            action_type=action.value,
            reason=reason.strip(),
            moderator_id=interaction.user.id,
            moderator_name=str(interaction.user),
            evidence_url=resolved_ev,
            flagged=flag_on_join,
        )

        ingame_note = ""
        if execute_ingame and action.value in {"kick", "ban"}:
            if cfg is not None and cfg.has_credentials() and _ROBLOX_NAME_RE.fullmatch(player.strip()):
                cmd = f":{action.value} {player.strip()} {reason.strip()[:120]}".strip()
                ok, detail = await bot.erlc.run_command(
                    cfg.resolve_authorization(), cfg.server_key, cmd
                )
                ingame_note = (
                    f"\n{em('checkmark', '✅')} Executed `{cmd}` in-game."
                    if ok
                    else f"\n⚠️ Case logged, but in-game command failed: {detail}"
                )
            else:
                ingame_note = "\n⚠️ Case logged, but ER:LC credentials are missing or username contains invalid characters."

        await record_audit_event(
            bot,
            guild.id,
            category="moderation",
            action=f"case.{action.value}",
            actor_id=interaction.user.id,
            actor_name=str(interaction.user),
            source="discord",
            target=case["target_username"],
            summary=f"Created Case #{case['case_number']} ({action.value}) for {case['target_username']}: {reason[:120]}",
            details={"case_number": case["case_number"], "flagged": flag_on_join, "execute_ingame": execute_ingame},
        )
        embed = build_case_embed(case, config=cfg)
        clean_note = ingame_note.strip()
        if clean_note:
            await interaction.followup.send(content=clean_note, embed=embed)
        else:
            await interaction.followup.send(embed=embed)

    @case_group.command(name="view", description="Inspect a player moderation case by case number")
    @app_commands.describe(case_number="Case number to view")
    async def case_view(interaction: discord.Interaction, case_number: int) -> None:
        checked = _check_mod(interaction)
        if checked is None:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Staff permissions required.", ephemeral=True
            )
            return
        guild, cfg = checked
        store = get_moderation_store(bot)
        case = await bot.db.run(store.get_case, guild.id, case_number)
        if case is None:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Case **#{case_number}** not found.", ephemeral=True
            )
            return
        await interaction.response.send_message(embed=build_case_embed(case, config=cfg), ephemeral=True)

    @case_group.command(name="flag", description="Toggle auto-alert when a player joins the ER:LC server")
    @app_commands.describe(case_number="Case number", flagged="Enable or disable join alert flag")
    async def case_flag(
        interaction: discord.Interaction,
        case_number: int,
        flagged: bool,
    ) -> None:
        checked = _check_mod(interaction)
        if checked is None:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Staff permissions required.", ephemeral=True
            )
            return
        guild, cfg = checked
        store = get_moderation_store(bot)
        updated = await bot.db.run(store.update_case, guild.id, case_number, flagged=flagged)
        if updated is None:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Case **#{case_number}** not found.", ephemeral=True
            )
            return
        await record_audit_event(
            bot,
            guild.id,
            category="moderation",
            action="case.flag",
            actor_id=interaction.user.id,
            actor_name=str(interaction.user),
            source="discord",
            target=updated["target_username"],
            summary=f"{'Flagged' if flagged else 'Unflagged'} Case #{case_number} ({updated['target_username']})",
        )
        await interaction.response.send_message(embed=build_case_embed(updated, config=cfg), ephemeral=True)

    @case_group.command(name="void", description="Void a player moderation case (Admin only)")
    @app_commands.describe(case_number="Case number to void", reason="Reason for voiding")
    async def case_void(
        interaction: discord.Interaction,
        case_number: int,
        reason: str = "",
    ) -> None:
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            return
        cfg = bot.config_store.get(guild.id)
        if not is_erlc_admin(interaction.user, cfg):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only ER:LC Admins can void moderation cases.",
                ephemeral=True,
            )
            return
        store = get_moderation_store(bot)
        updated = await bot.db.run(
            store.void_case,
            guild.id,
            case_number,
            voided_by=str(interaction.user),
            void_reason=reason,
        )
        if updated is None:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Case **#{case_number}** not found.", ephemeral=True
            )
            return
        await record_audit_event(
            bot,
            guild.id,
            category="moderation",
            action="case.void",
            actor_id=interaction.user.id,
            actor_name=str(interaction.user),
            source="discord",
            target=updated["target_username"],
            summary=f"Voided Case #{case_number} ({updated['target_username']}): {reason[:120] or 'No reason'}",
        )
        await interaction.response.send_message(embed=build_case_embed(updated, config=cfg))

    @app_commands.command(name="modlog", description="Search ER:LC player moderation cases")
    @app_commands.guild_only()
    @app_commands.describe(
        player="Filter by Roblox username or case #",
        action="Filter by punishment type",
        flagged_only="Only show active flagged players",
    )
    @app_commands.choices(
        action=[
            app_commands.Choice(name="Warning", value="warn"),
            app_commands.Choice(name="Kick", value="kick"),
            app_commands.Choice(name="Ban", value="ban"),
            app_commands.Choice(name="Note", value="note"),
        ]
    )
    async def modlog_cmd(
        interaction: discord.Interaction,
        player: str = "",
        action: app_commands.Choice[str] | None = None,
        flagged_only: bool = False,
    ) -> None:
        checked = _check_mod(interaction)
        if checked is None:
            await interaction.response.send_message(
                f"{em('failure', '❌')} Staff permissions required.", ephemeral=True
            )
            return
        guild, cfg = checked
        store = get_moderation_store(bot)
        cases, total = await bot.db.run(
            store.list_cases,
            guild.id,
            player_query=player,
            action_type=(action.value if action is not None else ""),
            flagged_only=flagged_only,
            limit=10,
        )
        title = f"🛡️ Player Modlog — {player}" if player.strip() else "🛡️ Recent Player Moderation Cases"
        embed = discord.Embed(
            title=title,
            description=f"Showing **{len(cases)}** of **{total}** matching case(s).",
            colour=resolve_embed_colour(cfg, DEFAULT_EMBED_ACCENT_COLOUR),
            timestamp=datetime.now(timezone.utc),
        )
        if not cases:
            embed.add_field(name="Cases", value="No moderation cases matched your search.", inline=False)
        else:
            for c in cases:
                icon, label = CASE_ACTION_LABELS.get(c["action_type"], ("📋", c["action_type"].title()))
                status_tags = ""
                if c.get("voided_at"):
                    status_tags += " `[VOIDED]`"
                elif c.get("flagged"):
                    status_tags += " 🚩"
                ev = f"\nEvidence: {c['evidence_url']}" if c.get("evidence_url") else ""
                embed.add_field(
                    name=f"#{c['case_number']} • {icon} {label} — {c['target_username']}{status_tags}",
                    value=f"{c['reason'][:220]}\n*By {c['moderator_name']} • <t:{int(c['created_at'])}:R>*{ev}",
                    inline=False,
                )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    bot.tree.add_command(case_group)
    bot.tree.add_command(modlog_cmd)


# ---------------------------------------------------------------------------
# Flagged Join Helper (called by erlc_logs.py)
# ---------------------------------------------------------------------------


async def maybe_alert_flagged_player_join(
    bot: Any,
    guild_id: int,
    config: GuildConfig,
    entry: dict[str, Any],
    fallback_channel: discord.TextChannel,
) -> int:
    """Check if a joining player has flagged cases; post alert & send Web Push."""
    if not bool(entry.get("Join", True)):
        return 0
    raw_player = str(entry.get("Player") or "")
    uname, rbx_id = parse_erlc_player(raw_player)
    if not uname or uname == "Unknown":
        return 0
    store = get_moderation_store(bot)
    flagged = await bot.db.run(store.get_flagged_cases_for_player, guild_id, uname, rbx_id)
    if not flagged:
        return 0

    guild = bot.get_guild(guild_id)
    alert_ch = (
        resolve_text_channel(guild, config.mod_case_alert_channel_id, bot=bot)
        if config.mod_case_alert_channel_id
        else None
    ) or fallback_channel
    embed = build_flagged_join_alert_embed(raw_player, flagged, config=config)
    try:
        await alert_ch.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except discord.HTTPException:
        pass
    schedule_push_event(
        bot,
        guild_id,
        event_type="flagged_join",
        title=f"🚩 Flagged Player Joined: {uname}",
        body=f"{uname} joined with {len(flagged)} active flagged case(s): {flagged[0]['reason'][:100]}",
        url=f"/dashboard/{guild_id}/cases?q={quote(uname)}",
        tag=f"flagged-{guild_id}-{uname.lower()}",
    )
    return len(flagged)


# ---------------------------------------------------------------------------
# Web Dashboard Routes (/dashboard/{guild_id}/cases)
# ---------------------------------------------------------------------------


def register_moderation_routes(
    dashboard: TicketDashboardServer,
    app: web.Application,
) -> None:
    """Register Player Moderation Cases & Mod Call Tracker dashboard pages."""

    async def _require_staff(request: web.Request) -> tuple[Any, Any, bool]:
        session = await dashboard._get_session_async(request)
        if session is None:
            raise web.HTTPFound(f"/auth/login?next={request.rel_url}")
        raw_gid = request.match_info["guild_id"]
        if not raw_gid.isdigit():
            raise web.HTTPNotFound(text="Server not found.")
        gid = int(raw_gid)
        guild = dashboard.bot.get_guild(gid)
        if guild is None:
            raise web.HTTPNotFound(text="Server not found.")
        owner_override = is_bot_owner(session.user_id, dashboard.bot)
        oauth_guild = next(
            (g for g in session.guilds if str(g.get("id")) == str(gid)), None
        )
        if oauth_guild is None and not owner_override:
            raise web.HTTPForbidden(text="You do not have access to this server.")
        is_staff, is_admin = await dashboard._resolve_guild_access(
            guild, session.user_id, oauth_guild
        )
        if not is_staff and not owner_override:
            raise web.HTTPForbidden(text="Staff access required.")
        return session, guild, (is_admin or owner_override)

    async def handle_cases_page(request: web.Request) -> web.StreamResponse:
        from erlc_bot.dashboard import _layout_page

        session, guild, is_admin = await _require_staff(request)
        q = request.query.get("q", "").strip()
        action = request.query.get("action", "all").strip().lower() or "all"
        flagged_only = request.query.get("flagged") == "1"
        flash = request.query.get("msg", "").strip()
        err = request.query.get("err", "").strip()

        store = get_moderation_store(dashboard.bot)
        cases, total = await dashboard.bot.db.run(
            store.list_cases,
            guild.id,
            player_query=q,
            action_type=("" if action == "all" else action),
            flagged_only=flagged_only,
            limit=50,
        )
        recent_calls = await dashboard.bot.db.run(store.list_mod_calls, guild.id, limit=20)
        mc_stats = await dashboard.bot.db.run(
            store.get_guild_modcall_stats, guild.id, since_ts=time.time() - 7 * 86400.0
        )

        flash_html = ""
        if flash:
            flash_html = f'<div class="alert alert-ok">{html.escape(flash)}</div>'
        elif err:
            flash_html = f'<div class="alert">{html.escape(err)}</div>'

        case_rows: list[str] = []
        for c in cases:
            icon, label = CASE_ACTION_LABELS.get(c["action_type"], ("📋", c["action_type"].title()))
            voided = c["voided_at"] is not None
            badge = (
                '<span class="pill" style="opacity:.6;">Voided</span>'
                if voided
                else (
                    '<span class="pill" style="background:rgba(239,68,68,.18);color:#fca5a5;">🚩 Flagged</span>'
                    if c["flagged"]
                    else '<span class="pill pill-open">Active</span>'
                )
            )
            ev_link = (
                f' <a href="{html.escape(c["evidence_url"])}" target="_blank" rel="noopener noreferrer" class="meta-pill">Evidence ↗</a>'
                if c.get("evidence_url")
                else ""
            )
            actions_html = ""
            if not voided:
                toggle_lbl = "Unflag" if c["flagged"] else "Flag"
                actions_html = f"""
                <form method="post" action="/dashboard/{guild.id}/cases/{c['case_number']}/flag" style="display:inline;">
                  <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
                  <input type="hidden" name="flagged" value="{'0' if c['flagged'] else '1'}">
                  <button class="btn btn-ghost btn-sm" type="submit">{toggle_lbl}</button>
                </form>
                """
                if is_admin:
                    actions_html += f"""
                    <form method="post" action="/dashboard/{guild.id}/cases/{c['case_number']}/void" style="display:inline;">
                      <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
                      <button class="btn btn-ghost btn-sm" type="submit">Void</button>
                    </form>
                    """
            case_rows.append(
                f"""
                <tr>
                  <td><strong>#{c['case_number']}</strong></td>
                  <td><code>{html.escape(c['target_username'])}</code></td>
                  <td><span class="pill">{icon} {html.escape(label)}</span></td>
                  <td>{html.escape(c['reason'])}{ev_link}</td>
                  <td>{html.escape(c['moderator_name'])}</td>
                  <td>{badge}</td>
                  <td style="white-space:nowrap;"><time data-ts="{int(c['created_at'])}" data-fmt="datetime"></time></td>
                  <td style="white-space:nowrap;">{actions_html}</td>
                </tr>
                """
            )

        call_rows: list[str] = []
        for mc in recent_calls:
            st = mc["status"]
            st_pill = {
                "open": '<span class="pill" style="background:rgba(234,179,8,.18);color:#fde047;">Open</span>',
                "claimed": '<span class="pill pill-accent">Claimed</span>',
                "resolved": '<span class="pill pill-open">Resolved</span>',
            }.get(st, '<span class="pill">Open</span>')
            call_rows.append(
                f"""
                <tr>
                  <td><strong>#{mc['id']}</strong></td>
                  <td><code>{html.escape(mc['caller_username'])}</code></td>
                  <td>{st_pill}</td>
                  <td>{html.escape(mc['claimed_by_name'] or '—')}</td>
                  <td>{html.escape(format_response_seconds(mc['response_seconds']))}</td>
                  <td>{html.escape(mc['resolution_note'] or '—')}</td>
                  <td style="white-space:nowrap;"><time data-ts="{int(mc['called_at'])}" data-fmt="relative"></time></td>
                </tr>
                """
            )

        top_responders_html = "".join(
            f'<span class="pill" style="margin-right:6px;">{html.escape(r["name"])}: <strong>{r["count"]}</strong> ({format_response_seconds(r["avg_response_seconds"])})</span>'
            for r in mc_stats["top_responders"]
        ) or '<span class="muted">No claimed mod calls in the last 7 days yet.</span>'

        body = f"""
        <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;margin-bottom:18px;">
          <div>
            <a class="meta-pill" href="/dashboard/{guild.id}">← Back to {html.escape(guild.name)}</a>
            <h1 style="margin:10px 0 4px;">Player Moderation Cases &amp; Mod Calls</h1>
            <p class="muted" style="margin:0;">Numbered ER:LC player punishments, join-alert flags, and live mod-call response tracking.</p>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <a class="btn btn-ghost btn-sm" href="/dashboard/{guild.id}/appeals">Ban Appeals →</a>
            <a class="btn btn-ghost btn-sm" href="/dashboard/{guild.id}/audit">Audit Log →</a>
          </div>
        </div>

        {flash_html}

        <div class="card" style="margin-bottom:18px;">
          <h3 style="margin:0 0 12px;">➕ Log New Player Case</h3>
          <form method="post" action="/dashboard/{guild.id}/cases/create" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:10px;align-items:end;">
            <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
            <div>
              <label class="muted" style="font-size:12px;display:block;margin-bottom:4px;">Roblox Username</label>
              <input class="input" type="text" name="target_username" required maxlength="64" placeholder="e.g. OfficerJoe">
            </div>
            <div>
              <label class="muted" style="font-size:12px;display:block;margin-bottom:4px;">Action</label>
              <select class="input" name="action_type">
                <option value="warn">⚠️ Warning</option>
                <option value="kick">👢 Kick</option>
                <option value="ban">🔨 Ban</option>
                <option value="note">📝 Note</option>
              </select>
            </div>
            <div>
              <label class="muted" style="font-size:12px;display:block;margin-bottom:4px;">Evidence URL (optional)</label>
              <input class="input" type="url" name="evidence_url" placeholder="https://...">
            </div>
            <div style="grid-column:1 / -1;">
              <label class="muted" style="font-size:12px;display:block;margin-bottom:4px;">Reason</label>
              <input class="input" type="text" name="reason" required maxlength="1000" placeholder="e.g. RDM near civilian spawn, ignored staff warning">
            </div>
            <div style="grid-column:1 / -1;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;">
              <label style="display:flex;align-items:center;gap:8px;font-size:13px;cursor:pointer;">
                <input type="checkbox" name="flagged" value="1">
                <span>🚩 Flag player (auto-alert staff &amp; push notify when they join the ER:LC server)</span>
              </label>
              <button class="btn btn-primary btn-sm" type="submit">Log Case</button>
            </div>
          </form>
        </div>

        <div class="card" style="margin-bottom:18px;">
          <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;margin-bottom:12px;">
            <h3 style="margin:0;">Player Cases ({total})</h3>
            <form method="get" action="/dashboard/{guild.id}/cases" style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
              <input class="input" type="search" name="q" value="{html.escape(q)}" placeholder="Search player, #case, reason..." style="min-width:200px;">
              <select class="input" name="action" style="width:auto;">
                <option value="all"{" selected" if action == "all" else ""}>All Actions</option>
                <option value="warn"{" selected" if action == "warn" else ""}>Warnings</option>
                <option value="kick"{" selected" if action == "kick" else ""}>Kicks</option>
                <option value="ban"{" selected" if action == "ban" else ""}>Bans</option>
                <option value="note"{" selected" if action == "note" else ""}>Notes</option>
              </select>
              <label style="font-size:13px;display:flex;align-items:center;gap:6px;">
                <input type="checkbox" name="flagged" value="1"{" checked" if flagged_only else ""}> Flagged only
              </label>
              <button class="btn btn-ghost btn-sm" type="submit">Filter</button>
            </form>
          </div>
          {
            f'<div class="table-wrap"><table><thead><tr><th>Case</th><th>Player</th><th>Action</th><th>Reason</th><th>Moderator</th><th>Status</th><th>Logged</th><th></th></tr></thead><tbody>{"".join(case_rows)}</tbody></table></div>'
            if case_rows
            else '<div class="empty">No player moderation cases recorded yet.</div>'
          }
        </div>

        <div class="card">
          <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;margin-bottom:10px;">
            <h3 style="margin:0;">🚨 Mod Call Response Tracker (7 Days)</h3>
            <div style="display:flex;gap:8px;flex-wrap:wrap;">
              <span class="pill">Total: <strong>{mc_stats['total']}</strong></span>
              <span class="pill pill-open">Resolved: <strong>{mc_stats['resolved']}</strong></span>
              <span class="pill pill-accent">Avg Response: <strong>{format_response_seconds(mc_stats['avg_response_seconds'])}</strong></span>
            </div>
          </div>
          <div style="margin-bottom:12px;">{top_responders_html}</div>
          {
            f'<div class="table-wrap"><table><thead><tr><th>ID</th><th>Caller</th><th>Status</th><th>Claimed By</th><th>Response</th><th>Resolution Note</th><th>When</th></tr></thead><tbody>{"".join(call_rows)}</tbody></table></div>'
            if call_rows
            else '<div class="empty">No ER:LC mod calls recorded yet. Enable the Mod Calls feed in Settings or Setup Wizard.</div>'
          }
        </div>
        """
        return web.Response(
            text=_layout_page(
                title=f"Moderation Cases — {guild.name}",
                body_html=body,
                session=session,
                is_owner=dashboard._is_owner_session(session),
            ),
            content_type="text/html",
        )

    async def handle_case_create(request: web.Request) -> web.StreamResponse:
        session, guild, _ = await _require_staff(request)
        form = await request.post()
        if not hmac.compare_digest(str(form.get("csrf_token") or ""), session.csrf_token):
            raise web.HTTPForbidden(text="Invalid CSRF token.")
        target = str(form.get("target_username") or "").strip()
        action_type = str(form.get("action_type") or "warn").strip().lower()
        reason = str(form.get("reason") or "").strip()
        evidence_url = str(form.get("evidence_url") or "").strip() or None
        flagged = str(form.get("flagged") or "") == "1"
        if not target or not reason:
            raise web.HTTPFound(f"/dashboard/{guild.id}/cases?err={quote('Player username and reason are required.')}")
        store = get_moderation_store(dashboard.bot)
        case = await dashboard.bot.db.run(
            store.create_case,
            guild_id=guild.id,
            target_username=target,
            action_type=action_type if action_type in VALID_CASE_ACTIONS else "warn",
            reason=reason,
            moderator_id=session.user_id,
            moderator_name=session.global_name,
            evidence_url=evidence_url,
            flagged=flagged,
        )
        await record_audit_event(
            dashboard.bot,
            guild.id,
            category="moderation",
            action=f"case.{case['action_type']}",
            actor_id=session.user_id,
            actor_name=session.global_name,
            source="web",
            target=case["target_username"],
            summary=f"Logged Case #{case['case_number']} ({case['action_type']}) for {case['target_username']}",
            details={"flagged": flagged},
        )
        ok_msg = f"Logged Case #{case['case_number']} for {case['target_username']}."
        raise web.HTTPFound(
            f"/dashboard/{guild.id}/cases?{urlencode({'msg': ok_msg})}"
        )

    async def handle_case_flag(request: web.Request) -> web.StreamResponse:
        session, guild, _ = await _require_staff(request)
        form = await request.post()
        if not hmac.compare_digest(str(form.get("csrf_token") or ""), session.csrf_token):
            raise web.HTTPForbidden(text="Invalid CSRF token.")
        raw_num = request.match_info["case_number"]
        if not raw_num.isdigit():
            raise web.HTTPBadRequest(text="Invalid case number.")
        flagged = str(form.get("flagged") or "") == "1"
        store = get_moderation_store(dashboard.bot)
        updated = await dashboard.bot.db.run(store.update_case, guild.id, int(raw_num), flagged=flagged)
        if updated is not None:
            await record_audit_event(
                dashboard.bot,
                guild.id,
                category="moderation",
                action="case.flag",
                actor_id=session.user_id,
                actor_name=session.global_name,
                source="web",
                target=updated["target_username"],
                summary=f"{'Flagged' if flagged else 'Unflagged'} Case #{updated['case_number']}",
            )
        raise web.HTTPFound(f"/dashboard/{guild.id}/cases?msg={quote('Updated case flag.')}")

    async def handle_case_void(request: web.Request) -> web.StreamResponse:
        session, guild, is_admin = await _require_staff(request)
        if not is_admin:
            raise web.HTTPForbidden(text="Admin access required to void cases.")
        form = await request.post()
        if not hmac.compare_digest(str(form.get("csrf_token") or ""), session.csrf_token):
            raise web.HTTPForbidden(text="Invalid CSRF token.")
        raw_num = request.match_info["case_number"]
        if not raw_num.isdigit():
            raise web.HTTPBadRequest(text="Invalid case number.")
        store = get_moderation_store(dashboard.bot)
        updated = await dashboard.bot.db.run(
            store.void_case,
            guild.id,
            int(raw_num),
            voided_by=session.global_name,
            void_reason=str(form.get("reason") or "Voided via Web Dashboard"),
        )
        if updated is not None:
            await record_audit_event(
                dashboard.bot,
                guild.id,
                category="moderation",
                action="case.void",
                actor_id=session.user_id,
                actor_name=session.global_name,
                source="web",
                target=updated["target_username"],
                summary=f"Voided Case #{updated['case_number']} ({updated['target_username']})",
            )
        raise web.HTTPFound(f"/dashboard/{guild.id}/cases?msg={quote('Voided moderation case.')}")

    app.router.add_get("/dashboard/{guild_id}/cases", handle_cases_page)
    app.router.add_post("/dashboard/{guild_id}/cases/create", handle_case_create)
    app.router.add_post("/dashboard/{guild_id}/cases/{case_number}/flag", handle_case_flag)
    app.router.add_post("/dashboard/{guild_id}/cases/{case_number}/void", handle_case_void)
