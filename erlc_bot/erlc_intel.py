"""ER:LC Server Intelligence & Automation: log history, telemetry, scheduled SSUs, automation, and web console."""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import math
import re
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Literal
from urllib.parse import quote

import discord
from aiohttp import web
from discord import app_commands

from erlc_bot.config import (
    DEFAULT_AUTO_JOIN_PM_MESSAGE,
    DEFAULT_EMBED_ACCENT_COLOUR,
    GuildConfig,
    guild_embed_colour,
    resolve_embed_colour,
)
from erlc_bot.erlc_api import STAFF_PERMISSIONS, build_join_url
from erlc_bot.permissions import can_run_erlc_command, is_erlc_mod, is_mod_manager
from erlc_bot.utils import is_bot_owner, resolve_text_channel
from erlc_bot.views import count_staff_players

if TYPE_CHECKING:
    from erlc_bot.dashboard import DashboardSession, TicketDashboardServer
    from erlc_bot.database import BotDatabase
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

VALID_RECURRENCES: frozenset[str] = frozenset({"none", "weekly"})
VALID_HINT_MODES: frozenset[str] = frozenset({"hint", "message"})
ALLOWED_CONSOLE_ACTIONS: frozenset[str] = frozenset({"pm", "hint", "message", "kick"})
DEFAULT_HISTORY_RETENTION_DAYS = 30
DEFAULT_TELEMETRY_RETENTION_DAYS = 7
DEFAULT_TELEMETRY_MAX_POINTS = 180
WEEKLY_SECONDS = 7 * 24 * 60 * 60
MAX_CONSOLE_MESSAGE_LEN = 200
_SAFE_TARGET_RE = re.compile(r"^[A-Za-z0-9_]{1,32}$")
_RELATIVE_TOKEN_RE = re.compile(r"(\d+)\s*(d|day|days|h|hr|hrs|hour|hours|m|min|mins|minute|minutes)", re.IGNORECASE)
_FEED_META: dict[str, tuple[str, str]] = {
    "joinlogs": ("🟢", "Join / Leave"),
    "killlogs": ("💀", "Kills"),
    "commandlogs": ("⚙️", "Commands"),
    "modcalls": ("🚨", "Mod Calls"),
}

AutoSSVHook = Callable[
    ["ErlcBot", discord.Guild, GuildConfig | None, "ScheduledSSU"],
    Awaitable[Any],
]


# ---------------------------------------------------------------------------
# JSON & sanitization helpers
# ---------------------------------------------------------------------------


def safe_json(value: Any) -> str:
    """Serialize *value* to JSON safe for embedding inside HTML ``<script>`` tags."""
    raw = json.dumps(value, separators=(",", ":"), ensure_ascii=False)
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _escape_like(raw: str) -> str:
    return raw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _clean_single_line(raw: str) -> str:
    return " ".join(raw.replace("\r", " ").replace("\n", " ").split()).strip()


def _has_control_chars(raw: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in raw)


def sanitize_console_action(
    action: str,
    *,
    target: str = "",
    message: str = "",
) -> tuple[str | None, str | None]:
    """Validate and build a safe ER:LC console command from allowlisted dashboard actions.

    Returns ``(command, error_message)``.
    """
    act = (action or "").strip().lower()
    if act not in ALLOWED_CONSOLE_ACTIONS:
        return None, "Action is not allowed. Allowed actions: pm, hint, message, kick."

    if _has_control_chars(target) or _has_control_chars(message):
        return None, "Input must not contain newlines or control characters."

    clean_target = target.strip()
    clean_msg = message.strip()

    if len(clean_msg) > MAX_CONSOLE_MESSAGE_LEN:
        return None, f"Message must be {MAX_CONSOLE_MESSAGE_LEN} characters or fewer."

    if act in {"hint", "message"}:
        if not clean_msg:
            return None, "Message text is required for this action."
        prefix = ":h" if act == "hint" else ":m"
        return f"{prefix} {clean_msg}", None

    if not clean_target:
        return None, "Target player username or Roblox ID is required."
    if not _SAFE_TARGET_RE.fullmatch(clean_target):
        return (
            None,
            "Target must be a valid Roblox username or user ID (letters, numbers, underscores only).",
        )

    if act == "pm":
        if not clean_msg:
            return None, "Private message text is required for :pm."
        return f":pm {clean_target} {clean_msg}", None

    # kick
    if clean_msg:
        return f":kick {clean_target} {clean_msg}", None
    return f":kick {clean_target}", None


def _get_erlc_client(bot: Any) -> Any:
    """Resolve the ER:LC API client on *bot*, supporting both ``erlc_client`` and ``erlc``."""
    return getattr(bot, "erlc_client", None) or getattr(bot, "erlc", None)


def _extract_player_label(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return "Unknown"
    cleaned = raw.strip()
    if ":" in cleaned:
        name, uid = cleaned.rsplit(":", 1)
        return f"{name} ({uid})"
    return cleaned


def _extract_player_name(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return "Unknown"
    return raw.strip()


def _make_entry_key(feed: str, entry: dict[str, Any]) -> str:
    """Deterministic deduplication key matching ``erlc_logs._entry_key``."""
    encoded = json.dumps(entry, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(f"{feed}:{encoded}".encode("utf-8")).hexdigest()[:24]
    ts = entry.get("Timestamp")
    return f"{ts}:{digest}" if ts is not None else digest


def _extract_entry_fields(feed: str, entry: dict[str, Any], *, fallback_ts: float) -> tuple[str, str, float]:
    """Return ``(player_name, summary, occurred_at)`` for one ER:LC log entry."""
    raw_ts = entry.get("Timestamp")
    occurred_at = (
        float(raw_ts)
        if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) and raw_ts > 0
        else fallback_ts
    )

    if feed == "joinlogs":
        raw_player = _extract_player_name(entry.get("Player"))
        label = _extract_player_label(entry.get("Player"))
        verb = "joined" if bool(entry.get("Join", True)) else "left"
        return raw_player, f"{label} {verb} the server", occurred_at

    if feed == "killlogs":
        raw_killer = _extract_player_name(entry.get("Killer"))
        killer_lbl = _extract_player_label(entry.get("Killer"))
        killed_lbl = _extract_player_label(entry.get("Killed"))
        return raw_killer, f"{killer_lbl} killed {killed_lbl}", occurred_at

    if feed == "commandlogs":
        raw_player = _extract_player_name(entry.get("Player"))
        label = _extract_player_label(entry.get("Player"))
        cmd = _clean_single_line(str(entry.get("Command") or "Unknown")).replace("`", "'")
        return raw_player, f"{label} ran {cmd}", occurred_at

    # modcalls (or unknown feed)
    raw_caller = _extract_player_name(entry.get("Caller") or entry.get("Player"))
    caller_lbl = _extract_player_label(entry.get("Caller") or entry.get("Player"))
    raw_mod = entry.get("Moderator")
    mod_lbl = _extract_player_label(raw_mod) if raw_mod else "Unclaimed"
    return raw_caller, f"Mod call by {caller_lbl} (Mod: {mod_lbl})", occurred_at


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class LogHistoryEntry:
    id: int
    guild_id: str
    feed: str
    entry_key: str
    player_name: str
    player_lower: str
    summary: str
    raw_json: str
    occurred_at: float
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "guild_id": self.guild_id,
            "feed": self.feed,
            "entry_key": self.entry_key,
            "player_name": self.player_name,
            "summary": self.summary,
            "occurred_at": self.occurred_at,
            "created_at": self.created_at,
        }


@dataclass(slots=True)
class ScheduledSSU:
    id: int
    guild_id: str
    title: str
    host_id: str
    scheduled_at: float
    recurrence: str
    channel_id: str | None
    role_id: str | None
    discord_event_id: str | None
    auto_ssv: bool
    reminder_30_sent: bool
    reminder_5_sent: bool
    triggered: bool
    status: str
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "guild_id": self.guild_id,
            "title": self.title,
            "host_id": self.host_id,
            "scheduled_at": self.scheduled_at,
            "recurrence": self.recurrence,
            "channel_id": self.channel_id,
            "role_id": self.role_id,
            "discord_event_id": self.discord_event_id,
            "auto_ssv": self.auto_ssv,
            "reminder_30_sent": self.reminder_30_sent,
            "reminder_5_sent": self.reminder_5_sent,
            "triggered": self.triggered,
            "status": self.status,
            "created_at": self.created_at,
        }


# ---------------------------------------------------------------------------
# 1. SQLite Schema & Store
# ---------------------------------------------------------------------------


def init_erlc_intel_tables(conn: sqlite3.Connection) -> None:
    """Create ER:LC intelligence & scheduling tables and indexes idempotently."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS erlc_log_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id TEXT NOT NULL,
            feed TEXT NOT NULL,
            entry_key TEXT NOT NULL,
            player_name TEXT NOT NULL,
            player_lower TEXT NOT NULL,
            summary TEXT NOT NULL,
            raw_json TEXT NOT NULL,
            occurred_at REAL NOT NULL,
            created_at REAL NOT NULL,
            UNIQUE(guild_id, feed, entry_key)
        );
        CREATE INDEX IF NOT EXISTS idx_erlc_log_history_guild_player_time
            ON erlc_log_history(guild_id, player_lower, occurred_at);

        CREATE TABLE IF NOT EXISTS erlc_telemetry_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id TEXT NOT NULL,
            player_count INTEGER NOT NULL,
            max_players INTEGER NOT NULL,
            queue_count INTEGER NOT NULL,
            staff_count INTEGER NOT NULL,
            recorded_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_erlc_telemetry_guild_time
            ON erlc_telemetry_snapshots(guild_id, recorded_at);

        CREATE TABLE IF NOT EXISTS scheduled_ssus (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id TEXT NOT NULL,
            title TEXT NOT NULL,
            host_id TEXT NOT NULL,
            scheduled_at REAL NOT NULL,
            recurrence TEXT NOT NULL DEFAULT 'none',
            channel_id TEXT,
            role_id TEXT,
            discord_event_id TEXT,
            auto_ssv INTEGER NOT NULL DEFAULT 0,
            reminder_30_sent INTEGER NOT NULL DEFAULT 0,
            reminder_5_sent INTEGER NOT NULL DEFAULT 0,
            triggered INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'scheduled',
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_scheduled_ssus_guild_time
            ON scheduled_ssus(guild_id, status, scheduled_at);
        """
    )


class ErlcIntelStore:
    """SQLite persistence helper for ER:LC log history, telemetry, and scheduled SSUs."""

    def __init__(self, db: BotDatabase) -> None:
        self.db = db
        with self.db._lock:
            init_erlc_intel_tables(self.db._conn)
            self.db._conn.commit()

    # -- Log history ---------------------------------------------------------

    def record_log_entries(
        self,
        guild_id: int | str,
        feed: str,
        entries: list[dict[str, Any]],
        *,
        now: float | None = None,
    ) -> int:
        """Persist ER:LC log entries with deduplication. Returns count of newly inserted rows."""
        if not entries:
            return 0
        ts_now = time.time() if now is None else float(now)
        gid = str(guild_id)
        feed_clean = feed.strip().lower()
        rows_to_insert: list[tuple[Any, ...]] = []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            entry_key = _make_entry_key(feed_clean, entry)
            player_name, summary, occurred_at = _extract_entry_fields(
                feed_clean, entry, fallback_ts=ts_now
            )
            raw_json = json.dumps(entry, sort_keys=True, separators=(",", ":"))
            rows_to_insert.append(
                (
                    gid,
                    feed_clean,
                    entry_key,
                    player_name,
                    player_name.lower(),
                    summary,
                    raw_json,
                    occurred_at,
                    ts_now,
                )
            )
        if not rows_to_insert:
            return 0

        with self.db._lock:
            before = self.db._conn.total_changes
            self.db._conn.executemany(
                """
                INSERT OR IGNORE INTO erlc_log_history (
                    guild_id, feed, entry_key, player_name, player_lower,
                    summary, raw_json, occurred_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows_to_insert,
            )
            self.db._conn.commit()
            return int(self.db._conn.total_changes - before)

    def query_player_history(
        self,
        guild_id: int | str,
        player_query: str,
        *,
        days: int = DEFAULT_HISTORY_RETENTION_DAYS,
        limit: int = 50,
        feed: str | None = None,
        now: float | None = None,
    ) -> list[LogHistoryEntry]:
        """Search archived ER:LC logs for *player_query* (case-insensitive exact/substring match)."""
        cleaned = player_query.strip().lower()
        if not cleaned:
            return []
        ts_now = time.time() if now is None else float(now)
        clamped_days = max(1, min(int(days), 365))
        clamped_limit = max(1, min(int(limit), 200))
        since_ts = ts_now - clamped_days * 86400.0
        like_pattern = f"%{_escape_like(cleaned)}%"

        clauses = [
            "guild_id = ?",
            "occurred_at >= ?",
            "(player_lower LIKE ? ESCAPE '\\' OR LOWER(summary) LIKE ? ESCAPE '\\')",
        ]
        params: list[Any] = [str(guild_id), since_ts, like_pattern, like_pattern]
        if feed and feed.strip().lower() != "all":
            clauses.append("feed = ?")
            params.append(feed.strip().lower())
        params.append(clamped_limit)

        with self.db._lock:
            rows = self.db._conn.execute(
                f"""
                SELECT * FROM erlc_log_history
                WHERE {' AND '.join(clauses)}
                ORDER BY occurred_at DESC, id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()

        return [
            LogHistoryEntry(
                id=int(r["id"]),
                guild_id=str(r["guild_id"]),
                feed=str(r["feed"]),
                entry_key=str(r["entry_key"]),
                player_name=str(r["player_name"]),
                player_lower=str(r["player_lower"]),
                summary=str(r["summary"]),
                raw_json=str(r["raw_json"]),
                occurred_at=float(r["occurred_at"]),
                created_at=float(r["created_at"]),
            )
            for r in rows
        ]

    def prune_old_history(
        self,
        retention_days: int = DEFAULT_HISTORY_RETENTION_DAYS,
        *,
        now: float | None = None,
    ) -> int:
        """Delete log history entries older than *retention_days*."""
        ts_now = time.time() if now is None else float(now)
        cutoff = ts_now - max(1, int(retention_days)) * 86400.0
        with self.db._lock:
            cur = self.db._conn.execute(
                "DELETE FROM erlc_log_history WHERE occurred_at < ?",
                (cutoff,),
            )
            self.db._conn.commit()
            return int(cur.rowcount)

    # -- Telemetry snapshots -------------------------------------------------

    def record_telemetry_snapshot(
        self,
        guild_id: int | str,
        player_count: int,
        max_players: int,
        queue_count: int,
        staff_count: int,
        *,
        recorded_at: float | None = None,
    ) -> int:
        """Record a single server telemetry sample."""
        ts = time.time() if recorded_at is None else float(recorded_at)
        with self.db._lock:
            cur = self.db._conn.execute(
                """
                INSERT INTO erlc_telemetry_snapshots (
                    guild_id, player_count, max_players, queue_count, staff_count, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    str(guild_id),
                    max(0, int(player_count)),
                    max(1, int(max_players)),
                    max(0, int(queue_count)),
                    max(0, int(staff_count)),
                    ts,
                ),
            )
            self.db._conn.commit()
            return int(cur.lastrowid or 0)

    def record_telemetry_from_server_data(
        self,
        guild_id: int | str,
        server_data: dict[str, Any],
        *,
        recorded_at: float | None = None,
    ) -> int:
        """Extract counts from an ER:LC v2 server payload and persist a telemetry snapshot."""
        cur_players = int(server_data.get("CurrentPlayers") or 0)
        max_players = max(60, int(server_data.get("MaxPlayers") or 60))
        queue = server_data.get("Queue")
        queue_count = len(queue) if isinstance(queue, list) else 0
        staff_count = count_staff_players(server_data)
        return self.record_telemetry_snapshot(
            guild_id,
            cur_players,
            max_players,
            queue_count,
            staff_count,
            recorded_at=recorded_at,
        )

    def get_telemetry_series(
        self,
        guild_id: int | str,
        hours: int = 24,
        *,
        max_points: int = DEFAULT_TELEMETRY_MAX_POINTS,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        """Return telemetry snapshots over the past *hours* (downsampled cleanly to ``<= max_points``)."""
        ts_now = time.time() if now is None else float(now)
        clamped_hours = max(1, min(int(hours), 168))
        since_ts = ts_now - clamped_hours * 3600.0
        with self.db._lock:
            rows = self.db._conn.execute(
                """
                SELECT player_count, max_players, queue_count, staff_count, recorded_at
                FROM erlc_telemetry_snapshots
                WHERE guild_id = ? AND recorded_at >= ?
                ORDER BY recorded_at ASC, id ASC
                """,
                (str(guild_id), since_ts),
            ).fetchall()

        points = [
            {
                "player_count": int(r["player_count"]),
                "max_players": int(r["max_players"]),
                "queue_count": int(r["queue_count"]),
                "staff_count": int(r["staff_count"]),
                "recorded_at": float(r["recorded_at"]),
            }
            for r in rows
        ]

        limit = max(2, int(max_points))
        if len(points) <= limit:
            return points

        # Bucket downsample into at most `limit` contiguous chunks preserving peaks & averages
        bucket_size = math.ceil(len(points) / limit)
        downsampled: list[dict[str, Any]] = []
        for idx in range(0, len(points), bucket_size):
            chunk = points[idx : idx + bucket_size]
            n = len(chunk)
            downsampled.append(
                {
                    "player_count": round(sum(p["player_count"] for p in chunk) / n),
                    "max_players": max(p["max_players"] for p in chunk),
                    "queue_count": round(sum(p["queue_count"] for p in chunk) / n),
                    "staff_count": round(sum(p["staff_count"] for p in chunk) / n),
                    "recorded_at": round(sum(p["recorded_at"] for p in chunk) / n, 2),
                }
            )
        return downsampled

    def prune_old_telemetry(
        self,
        retention_days: int = DEFAULT_TELEMETRY_RETENTION_DAYS,
        *,
        now: float | None = None,
    ) -> int:
        """Delete telemetry snapshots older than *retention_days*."""
        ts_now = time.time() if now is None else float(now)
        cutoff = ts_now - max(1, int(retention_days)) * 86400.0
        with self.db._lock:
            cur = self.db._conn.execute(
                "DELETE FROM erlc_telemetry_snapshots WHERE recorded_at < ?",
                (cutoff,),
            )
            self.db._conn.commit()
            return int(cur.rowcount)

    # -- Scheduled SSUs ------------------------------------------------------

    @staticmethod
    def _row_to_ssu(r: sqlite3.Row) -> ScheduledSSU:
        return ScheduledSSU(
            id=int(r["id"]),
            guild_id=str(r["guild_id"]),
            title=str(r["title"]),
            host_id=str(r["host_id"]),
            scheduled_at=float(r["scheduled_at"]),
            recurrence=str(r["recurrence"]),
            channel_id=str(r["channel_id"]) if r["channel_id"] is not None else None,
            role_id=str(r["role_id"]) if r["role_id"] is not None else None,
            discord_event_id=(
                str(r["discord_event_id"]) if r["discord_event_id"] is not None else None
            ),
            auto_ssv=bool(r["auto_ssv"]),
            reminder_30_sent=bool(r["reminder_30_sent"]),
            reminder_5_sent=bool(r["reminder_5_sent"]),
            triggered=bool(r["triggered"]),
            status=str(r["status"]),
            created_at=float(r["created_at"]),
        )

    def create_scheduled_ssu(
        self,
        guild_id: int | str,
        title: str,
        host_id: int | str,
        scheduled_at: float,
        *,
        recurrence: str = "none",
        channel_id: int | str | None = None,
        role_id: int | str | None = None,
        discord_event_id: int | str | None = None,
        auto_ssv: bool = False,
        now: float | None = None,
    ) -> ScheduledSSU:
        rec = recurrence.strip().lower()
        if rec not in VALID_RECURRENCES:
            rec = "none"
        ts_now = time.time() if now is None else float(now)
        clean_title = _clean_single_line(title)[:120] or "Scheduled SSU"
        ch_str = str(channel_id) if channel_id is not None else None
        role_str = str(role_id) if role_id is not None else None
        evt_str = str(discord_event_id) if discord_event_id is not None else None

        with self.db._lock:
            cur = self.db._conn.execute(
                """
                INSERT INTO scheduled_ssus (
                    guild_id, title, host_id, scheduled_at, recurrence,
                    channel_id, role_id, discord_event_id, auto_ssv,
                    reminder_30_sent, reminder_5_sent, triggered, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 'scheduled', ?)
                """,
                (
                    str(guild_id),
                    clean_title,
                    str(host_id),
                    float(scheduled_at),
                    rec,
                    ch_str,
                    role_str,
                    evt_str,
                    1 if auto_ssv else 0,
                    ts_now,
                ),
            )
            row_id = int(cur.lastrowid or 0)
            self.db._conn.commit()
            row = self.db._conn.execute(
                "SELECT * FROM scheduled_ssus WHERE id = ?", (row_id,)
            ).fetchone()
        assert row is not None
        return self._row_to_ssu(row)

    def get_scheduled_ssu(
        self, guild_id: int | str, schedule_id: int
    ) -> ScheduledSSU | None:
        with self.db._lock:
            row = self.db._conn.execute(
                "SELECT * FROM scheduled_ssus WHERE guild_id = ? AND id = ?",
                (str(guild_id), int(schedule_id)),
            ).fetchone()
        return self._row_to_ssu(row) if row is not None else None

    def list_upcoming_ssus(
        self, guild_id: int | str, *, limit: int = 25
    ) -> list[ScheduledSSU]:
        with self.db._lock:
            rows = self.db._conn.execute(
                """
                SELECT * FROM scheduled_ssus
                WHERE guild_id = ? AND status = 'scheduled'
                ORDER BY scheduled_at ASC, id ASC
                LIMIT ?
                """,
                (str(guild_id), max(1, int(limit))),
            ).fetchall()
        return [self._row_to_ssu(r) for r in rows]

    def list_all_active_ssus(self) -> list[ScheduledSSU]:
        with self.db._lock:
            rows = self.db._conn.execute(
                """
                SELECT * FROM scheduled_ssus
                WHERE status = 'scheduled'
                ORDER BY scheduled_at ASC, id ASC
                """
            ).fetchall()
        return [self._row_to_ssu(r) for r in rows]

    def cancel_scheduled_ssu(
        self, guild_id: int | str, schedule_id: int
    ) -> ScheduledSSU | None:
        with self.db._lock:
            row = self.db._conn.execute(
                "SELECT * FROM scheduled_ssus WHERE guild_id = ? AND id = ? AND status = 'scheduled'",
                (str(guild_id), int(schedule_id)),
            ).fetchone()
            if row is None:
                return None
            self.db._conn.execute(
                "UPDATE scheduled_ssus SET status = 'cancelled' WHERE id = ?",
                (int(schedule_id),),
            )
            self.db._conn.commit()
            updated = self.db._conn.execute(
                "SELECT * FROM scheduled_ssus WHERE id = ?",
                (int(schedule_id),),
            ).fetchone()
        return self._row_to_ssu(updated) if updated is not None else None

    def update_scheduled_ssu_event_id(
        self, schedule_id: int, discord_event_id: str | None
    ) -> None:
        with self.db._lock:
            self.db._conn.execute(
                "UPDATE scheduled_ssus SET discord_event_id = ? WHERE id = ?",
                (discord_event_id, int(schedule_id)),
            )
            self.db._conn.commit()

    def mark_ssu_reminder_sent(
        self, schedule_id: int, which: Literal["30", "5"]
    ) -> None:
        with self.db._lock:
            if which == "30":
                self.db._conn.execute(
                    "UPDATE scheduled_ssus SET reminder_30_sent = 1 WHERE id = ?",
                    (int(schedule_id),),
                )
            else:
                self.db._conn.execute(
                    "UPDATE scheduled_ssus SET reminder_30_sent = 1, reminder_5_sent = 1 WHERE id = ?",
                    (int(schedule_id),),
                )
            self.db._conn.commit()

    def mark_ssu_triggered(
        self,
        schedule_id: int,
        *,
        now: float | None = None,
    ) -> ScheduledSSU | None:
        """Mark an SSU triggered, advancing weekly schedules by 7 days and resetting flags."""
        ts_now = time.time() if now is None else float(now)
        with self.db._lock:
            row = self.db._conn.execute(
                "SELECT * FROM scheduled_ssus WHERE id = ?",
                (int(schedule_id),),
            ).fetchone()
            if row is None:
                return None
            recurrence = str(row["recurrence"])
            if recurrence == "weekly":
                next_at = float(row["scheduled_at"]) + WEEKLY_SECONDS
                while next_at <= ts_now:
                    next_at += WEEKLY_SECONDS
                self.db._conn.execute(
                    """
                    UPDATE scheduled_ssus
                    SET scheduled_at = ?,
                        reminder_30_sent = 0,
                        reminder_5_sent = 0,
                        triggered = 0,
                        discord_event_id = NULL,
                        status = 'scheduled'
                    WHERE id = ?
                    """,
                    (next_at, int(schedule_id)),
                )
            else:
                self.db._conn.execute(
                    """
                    UPDATE scheduled_ssus
                    SET triggered = 1,
                        status = 'completed'
                    WHERE id = ?
                    """,
                    (int(schedule_id),),
                )
            self.db._conn.commit()
            updated = self.db._conn.execute(
                "SELECT * FROM scheduled_ssus WHERE id = ?",
                (int(schedule_id),),
            ).fetchone()
        return self._row_to_ssu(updated) if updated is not None else None


def get_erlc_intel_store(bot: Any) -> ErlcIntelStore:
    """Return (or lazily attach) the :class:`ErlcIntelStore` bound to *bot.db*."""
    existing = getattr(bot, "erlc_intel_store", None)
    if isinstance(existing, ErlcIntelStore):
        return existing
    store = ErlcIntelStore(bot.db)
    try:
        setattr(bot, "erlc_intel_store", store)
    except AttributeError:
        pass
    return store


def summarize_telemetry_series(points: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute peak/average summary metrics for a telemetry series."""
    if not points:
        return {
            "count": 0,
            "peak_players": 0,
            "avg_players": 0.0,
            "peak_queue": 0,
            "avg_staff": 0.0,
            "latest_players": 0,
            "max_players": 60,
        }
    n = len(points)
    return {
        "count": n,
        "peak_players": max(int(p["player_count"]) for p in points),
        "avg_players": round(sum(int(p["player_count"]) for p in points) / n, 1),
        "peak_queue": max(int(p["queue_count"]) for p in points),
        "avg_staff": round(sum(int(p["staff_count"]) for p in points) / n, 1),
        "latest_players": int(points[-1]["player_count"]),
        "max_players": max(int(p["max_players"]) for p in points),
    }


# ---------------------------------------------------------------------------
# 2. Automated In-Game Hints & Staff-Ratio Alerts
# ---------------------------------------------------------------------------


_JOIN_PM_COOLDOWN_SECONDS = 300.0
_MAX_JOIN_PMS_PER_TICK = 5


def _extract_player_identity(entry: dict[str, Any]) -> tuple[str, str] | None:
    """Return ``(stable_key, target_username)`` from an ER:LC Players API entry."""
    raw = entry.get("Player")
    if not isinstance(raw, str) or not raw.strip():
        return None
    parts = raw.strip().split(":", 1)
    username = parts[0].strip()
    if not username or not _SAFE_TARGET_RE.fullmatch(username):
        return None
    stable_key = parts[1].strip() if len(parts) == 2 and parts[1].strip() else username.lower()
    return stable_key, username


def _render_ingame_template(
    template: str,
    *,
    server_name: str,
    join_code: str,
    player_name: str = "",
) -> str:
    """Expand ``{server}``, ``{code}``, and ``{player}`` placeholders into a single safe line."""
    rendered = (
        template.replace("{server}", server_name)
        .replace("{code}", join_code or "N/A")
        .replace("{player}", player_name or "Player")
    )
    return _clean_single_line(rendered)[:MAX_CONSOLE_MESSAGE_LEN]


def _resolve_hint_command(raw_line: str, default_mode: str) -> tuple[str, str]:
    """Return ``(prefix, body)`` supporting optional per-line ``:m `` or ``:h `` prefixes."""
    cleaned = _clean_single_line(raw_line)
    lower = cleaned.lower()
    if lower.startswith(":m "):
        return ":m", cleaned[3:].strip()
    if lower.startswith(":h "):
        return ":h", cleaned[3:].strip()
    prefix = ":m" if default_mode == "message" else ":h"
    return prefix, cleaned


class ErlcAutomationEngine:
    """Per-guild runtime state for join welcome PMs, rotating :h/:m hints, and staff alerts."""

    def __init__(self) -> None:
        self._last_hint_at: dict[int, float] = {}
        self._hint_cursor: dict[int, int] = defaultdict(int)
        self._last_ratio_alert_at: dict[int, float] = {}
        self._known_players: dict[int, set[str]] = {}
        self._last_join_pm_at: dict[tuple[int, str], float] = {}

    def reset_guild(self, guild_id: int) -> None:
        self._last_hint_at.pop(guild_id, None)
        self._hint_cursor.pop(guild_id, None)
        self._last_ratio_alert_at.pop(guild_id, None)
        self._known_players.pop(guild_id, None)
        for key in [k for k in self._last_join_pm_at if k[0] == guild_id]:
            self._last_join_pm_at.pop(key, None)

    async def tick(
        self,
        bot: Any,
        guild: discord.Guild,
        cfg: GuildConfig,
        server_info: dict[str, Any] | None,
        players: list[dict[str, Any]] | None,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts_now = time.time() if now is None else float(now)

        player_list: list[dict[str, Any]] = [
            p for p in (players or []) if isinstance(p, dict)
        ]
        if (
            not player_list
            and isinstance(server_info, dict)
            and isinstance(server_info.get("Players"), list)
        ):
            player_list = [p for p in server_info["Players"] if isinstance(p, dict)]

        raw_player_count = (
            server_info.get("CurrentPlayers")
            if isinstance(server_info, dict)
            else None
        )
        if isinstance(raw_player_count, int) and not isinstance(raw_player_count, bool):
            player_count = max(raw_player_count, len(player_list))
        else:
            player_count = len(player_list)

        online_staff = sum(
            1 for p in player_list if p.get("Permission") in STAFF_PERMISSIONS
        )

        session_state = str(
            getattr(cfg, "last_session_state", None)
            or getattr(cfg, "session_state", None)
            or ""
        ).strip().lower()
        ssu_active = (
            session_state in {"startup", "up", "online", "ssu", "active"}
            or player_count > 0
        )

        server_name = cfg.resolve_server_name(server_info)
        join_key = cfg.resolve_join_key(server_info) or ""

        join_pms_sent: list[str] = []
        hint_sent = False
        hint_command: str | None = None
        ratio_alert_sent = False

        # --- Auto Welcome PM on Player Join ---
        current_identities: dict[str, str] = {}
        for p in player_list:
            ident = _extract_player_identity(p)
            if ident is not None:
                current_identities[ident[0]] = ident[1]
        current_keys = set(current_identities.keys())
        prev_keys = self._known_players.get(guild.id)
        self._known_players[guild.id] = current_keys

        auto_join_pm_enabled = bool(getattr(cfg, "auto_join_pm_enabled", False))
        if (
            prev_keys is not None
            and auto_join_pm_enabled
            and current_keys
            and cfg.has_credentials()
        ):
            new_keys = [k for k in current_identities if k not in prev_keys]
            if new_keys:
                erlc_client = _get_erlc_client(bot)
                pm_template = (
                    str(getattr(cfg, "auto_join_pm_message", "") or "").strip()
                    or DEFAULT_AUTO_JOIN_PM_MESSAGE
                )
                if erlc_client is not None:
                    sent_count = 0
                    for pkey in new_keys:
                        if sent_count >= _MAX_JOIN_PMS_PER_TICK:
                            break
                        last_pm = self._last_join_pm_at.get((guild.id, pkey))
                        if last_pm is not None and (ts_now - last_pm) < _JOIN_PM_COOLDOWN_SECONDS:
                            continue
                        username = current_identities[pkey]
                        rendered_pm = _render_ingame_template(
                            pm_template,
                            server_name=server_name,
                            join_code=join_key,
                            player_name=username,
                        )
                        if not rendered_pm:
                            continue
                        cmd = f":pm {username} {rendered_pm}"
                        try:
                            ok, err = await erlc_client.run_command(
                                cfg.resolve_authorization(), cfg.server_key, cmd
                            )
                        except Exception:
                            logger.warning(
                                "Auto join PM command raised for guild %s (%s)",
                                guild.id,
                                username,
                                exc_info=True,
                            )
                            ok, err = False, "exception"
                        if ok:
                            self._last_join_pm_at[(guild.id, pkey)] = ts_now
                            join_pms_sent.append(username)
                            sent_count += 1
                        else:
                            logger.debug(
                                "Auto join PM failed for guild %s (%s): %s",
                                guild.id,
                                username,
                                err,
                            )

        # --- Auto-Hints / Rotating :m and :h Messages ---
        auto_hint_enabled = bool(getattr(cfg, "auto_hint_enabled", False))
        raw_messages = getattr(cfg, "auto_hint_messages", None)
        hint_messages = (
            [
                cleaned
                for m in raw_messages
                if isinstance(m, str) and (cleaned := _clean_single_line(m))
            ]
            if isinstance(raw_messages, list)
            else []
        )

        if auto_hint_enabled and ssu_active and hint_messages and cfg.has_credentials():
            interval_min = max(
                1, int(getattr(cfg, "auto_hint_interval_minutes", 15) or 15)
            )
            interval_sec = interval_min * 60.0
            last_sent = self._last_hint_at.get(guild.id)
            if last_sent is None or (ts_now - last_sent) >= interval_sec:
                idx = self._hint_cursor[guild.id] % len(hint_messages)
                mode = str(getattr(cfg, "auto_hint_mode", "hint") or "hint").strip().lower()
                prefix, raw_body = _resolve_hint_command(hint_messages[idx], mode)
                msg_text = _render_ingame_template(
                    raw_body,
                    server_name=server_name,
                    join_code=join_key,
                )
                cmd = f"{prefix} {msg_text}"
                erlc_client = _get_erlc_client(bot)
                if erlc_client is not None and msg_text:
                    try:
                        ok, err = await erlc_client.run_command(
                            cfg.resolve_authorization(), cfg.server_key, cmd
                        )
                    except Exception:
                        logger.warning(
                            "Auto-hint command raised for guild %s",
                            guild.id,
                            exc_info=True,
                        )
                        ok, err = False, "exception"
                    if ok:
                        hint_sent = True
                        hint_command = cmd
                        self._last_hint_at[guild.id] = ts_now
                        self._hint_cursor[guild.id] = (idx + 1) % len(hint_messages)
                    else:
                        logger.debug(
                            "Auto-hint command failed for guild %s: %s", guild.id, err
                        )

        # --- Staff-Ratio Alert ---
        ratio_enabled = bool(getattr(cfg, "staff_ratio_alert_enabled", False))
        if ratio_enabled:
            min_players = max(
                1, int(getattr(cfg, "staff_ratio_min_players", 10) or 10)
            )
            min_staff = max(
                1, int(getattr(cfg, "staff_ratio_min_staff", 2) or 2)
            )
            cooldown_min = max(
                1, int(getattr(cfg, "staff_ratio_cooldown_minutes", 30) or 30)
            )
            cooldown_sec = cooldown_min * 60.0
            alert_channel_id = getattr(cfg, "staff_ratio_alert_channel_id", None)
            alert_role_id = getattr(cfg, "staff_ratio_alert_role_id", None)

            if player_count >= min_players and online_staff < min_staff:
                last_alert = self._last_ratio_alert_at.get(guild.id)
                if last_alert is None or (ts_now - last_alert) >= cooldown_sec:
                    channel = resolve_text_channel(guild, alert_channel_id, bot=bot)
                    if channel is not None:
                        embed = discord.Embed(
                            title="⚠️ Low Staff-to-Player Ratio Alert",
                            description=(
                                f"**{server_name}** currently has **{player_count}** player(s) online "
                                f"with only **{online_staff}** staff in-game "
                                f"(minimum required: **{min_staff}** when **{min_players}+** players are online)."
                            ),
                            colour=resolve_embed_colour(cfg, discord.Colour.orange()),
                            timestamp=datetime.fromtimestamp(ts_now, tz=timezone.utc),
                        )
                        embed.add_field(name="Players Online", value=str(player_count), inline=True)
                        embed.add_field(name="Staff Online", value=str(online_staff), inline=True)
                        embed.add_field(name="Required Staff", value=str(min_staff), inline=True)
                        if join_key:
                            embed.add_field(
                                name="Join Code",
                                value=f"[`{join_key}`]({build_join_url(join_key)})",
                                inline=False,
                            )

                        send_kwargs: dict[str, Any] = {"embed": embed}
                        if isinstance(alert_role_id, int) and not isinstance(alert_role_id, bool):
                            send_kwargs["content"] = f"<@&{alert_role_id}>"
                            send_kwargs["allowed_mentions"] = discord.AllowedMentions(
                                roles=[discord.Object(id=alert_role_id)],
                                everyone=False,
                                users=False,
                            )
                        else:
                            send_kwargs["allowed_mentions"] = discord.AllowedMentions.none()

                        try:
                            await channel.send(**send_kwargs)
                            self._last_ratio_alert_at[guild.id] = ts_now
                            ratio_alert_sent = True
                            from erlc_bot.web_push import schedule_push_event

                            schedule_push_event(
                                bot,
                                guild.id,
                                event_type="low_staff",
                                title=f"⚠️ Low Staff Ratio — {server_name}",
                                body=f"{player_count} players online with only {online_staff}/{min_staff} staff.",
                                url=f"/dashboard/{guild.id}/erlc",
                                tag=f"low-staff-{guild.id}",
                            )
                        except discord.HTTPException as exc:
                            logger.warning(
                                "Could not send staff-ratio alert for guild %s: %s",
                                guild.id,
                                exc,
                            )

        return {
            "join_pms_sent": join_pms_sent,
            "hint_sent": hint_sent,
            "hint_command": hint_command,
            "ratio_alert_sent": ratio_alert_sent,
            "player_count": player_count,
            "staff_count": online_staff,
            "ssu_active": ssu_active,
        }


def get_automation_engine(bot: Any) -> ErlcAutomationEngine:
    """Return (or lazily attach) the :class:`ErlcAutomationEngine` for *bot*."""
    existing = getattr(bot, "erlc_automation_engine", None)
    if isinstance(existing, ErlcAutomationEngine):
        return existing
    engine = ErlcAutomationEngine()
    try:
        setattr(bot, "erlc_automation_engine", engine)
    except AttributeError:
        pass
    return engine


async def run_erlc_automation_tick(
    bot: Any,
    guild: discord.Guild,
    cfg: GuildConfig,
    server_info: dict[str, Any] | None,
    players: list[dict[str, Any]] | None,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    """Run one automation tick (auto-hints + staff-ratio alerts) for *guild*."""
    engine = get_automation_engine(bot)
    return await engine.tick(bot, guild, cfg, server_info, players, now=now)


# ---------------------------------------------------------------------------
# 3. Scheduled SSU Tick & Discord Scheduled Event Helpers
# ---------------------------------------------------------------------------


def parse_ssu_schedule_time(raw: str, *, now: float | None = None) -> float:
    """Parse relative durations (``60m``, ``2h``, ``1h30m``) or UTC/ISO timestamps into epoch seconds."""
    ts_now = time.time() if now is None else float(now)
    text = (raw or "").strip()
    if not text:
        raise ValueError("Provide a time such as `60m`, `2h`, or `2026-12-26 18:00` (UTC).")

    # Plain integer: interpret as minutes if small, or epoch seconds if >= 1e9
    if text.isdigit():
        num = int(text)
        if num >= 1_000_000_000:
            target = float(num)
            if target <= ts_now:
                raise ValueError("Scheduled time must be in the future.")
            return target
        if num < 1 or num > 365 * 24 * 60:
            raise ValueError("Minutes must be between 1 and 525600.")
        return ts_now + num * 60.0

    # Relative pattern e.g. "in 30m", "2h", "1h 30m", "1d2h"
    rel_candidate = re.sub(r"^in\s+", "", text, flags=re.IGNORECASE).strip()
    tokens = _RELATIVE_TOKEN_RE.findall(rel_candidate)
    if tokens and _RELATIVE_TOKEN_RE.sub("", rel_candidate).strip() == "":
        total_seconds = 0
        for amount_str, unit in tokens:
            amount = int(amount_str)
            u = unit.lower()
            if u.startswith("d"):
                total_seconds += amount * 86400
            elif u.startswith("h"):
                total_seconds += amount * 3600
            else:
                total_seconds += amount * 60
        if total_seconds < 60:
            raise ValueError("Schedule must be at least 1 minute in the future.")
        if total_seconds > 365 * 86400:
            raise ValueError("Schedule cannot be more than 365 days in the future.")
        return ts_now + float(total_seconds)

    # ISO-8601 / YYYY-MM-DD HH:MM UTC
    iso_text = text
    if iso_text.upper().endswith(" UTC"):
        iso_text = iso_text[:-4].strip() + "+00:00"
    elif iso_text.endswith("Z") or iso_text.endswith("z"):
        iso_text = iso_text[:-1] + "+00:00"

    try:
        dt = datetime.fromisoformat(iso_text)
    except ValueError as exc:
        raise ValueError(
            "Invalid time format. Use relative (`60m`, `2h`, `1h30m`) or UTC/ISO (`YYYY-MM-DD HH:MM`)."
        ) from exc

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)

    target_ts = dt.timestamp()
    if target_ts <= ts_now:
        raise ValueError("Scheduled time must be in the future (times without timezone are UTC).")
    if target_ts > ts_now + 365 * 86400:
        raise ValueError("Scheduled time cannot be more than 365 days in the future.")
    return target_ts


async def create_discord_scheduled_event_best_effort(
    guild: discord.Guild,
    *,
    title: str,
    scheduled_at: float,
    description: str = "",
    duration_hours: int = 2,
) -> str | None:
    """Create an external Discord Scheduled Event without failing if lacking ``manage_events``."""
    create_fn = getattr(guild, "create_scheduled_event", None)
    if not callable(create_fn):
        return None
    me = getattr(guild, "me", None)
    perms = getattr(me, "guild_permissions", None)
    if perms is not None and not getattr(perms, "manage_events", False):
        return None

    start_dt = datetime.fromtimestamp(scheduled_at, tz=timezone.utc)
    end_dt = start_dt + timedelta(hours=max(1, duration_hours))
    try:
        event = await create_fn(
            name=title[:100],
            start_time=start_dt,
            end_time=end_dt,
            entity_type=discord.EntityType.external,
            privacy_level=discord.PrivacyLevel.guild_only,
            location="ER:LC Private Server",
            description=(description or "Scheduled ER:LC Server Startup (SSU)")[:1000],
        )
        evt_id = getattr(event, "id", None)
        return str(evt_id) if evt_id is not None else None
    except (discord.Forbidden, discord.HTTPException, TypeError, AttributeError) as exc:
        logger.debug("Best-effort Discord scheduled event creation skipped in guild %s: %s", guild.id, exc)
        return None


async def delete_discord_scheduled_event_best_effort(
    guild: discord.Guild,
    event_id: str | int | None,
) -> bool:
    """Delete a Discord Scheduled Event best-effort without raising."""
    if not event_id:
        return False
    try:
        eid = int(event_id)
    except (TypeError, ValueError):
        return False

    event: Any = None
    get_fn = getattr(guild, "get_scheduled_event", None)
    if callable(get_fn):
        event = get_fn(eid)
    if event is None:
        fetch_fn = getattr(guild, "fetch_scheduled_event", None)
        if callable(fetch_fn):
            try:
                event = await fetch_fn(eid)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return False
    if event is None or not hasattr(event, "delete"):
        return False
    try:
        await event.delete()
        return True
    except (discord.NotFound, discord.Forbidden, discord.HTTPException) as exc:
        logger.debug("Best-effort Discord scheduled event deletion skipped: %s", exc)
        return False


def _resolve_ssu_channel(
    bot: Any, guild: discord.Guild, cfg: GuildConfig | None, ssu: ScheduledSSU
) -> discord.TextChannel | None:
    candidate_ids: list[int] = []
    if ssu.channel_id and ssu.channel_id.isdigit():
        candidate_ids.append(int(ssu.channel_id))
    if cfg is not None:
        if isinstance(cfg.session_channel_id, int):
            candidate_ids.append(cfg.session_channel_id)
        if isinstance(cfg.status_channel_id, int):
            candidate_ids.append(cfg.status_channel_id)
    for cid in candidate_ids:
        ch = resolve_text_channel(guild, cid, bot=bot)
        if ch is not None:
            return ch
    return None


def _ssu_ping_kwargs(
    ssu: ScheduledSSU, cfg: GuildConfig | None
) -> tuple[str | None, discord.AllowedMentions]:
    role_ids: list[int] = []
    if ssu.role_id and ssu.role_id.isdigit():
        role_ids.append(int(ssu.role_id))
    elif cfg is not None and cfg.ping_role_ids:
        role_ids.extend(cfg.ping_role_ids)

    if role_ids:
        content = " ".join(f"<@&{rid}>" for rid in role_ids)
        mentions = discord.AllowedMentions(
            roles=[discord.Object(id=rid) for rid in role_ids],
            everyone=False,
            users=False,
        )
        return content, mentions
    return None, discord.AllowedMentions.none()


async def run_scheduled_ssu_tick(
    bot: Any,
    *,
    now: float | None = None,
    auto_ssv_hook: AutoSSVHook | None = None,
) -> dict[str, int]:
    """Process upcoming scheduled SSUs: send 30m/5m reminders and trigger/roll over due SSUs."""
    ts_now = time.time() if now is None else float(now)
    store = get_erlc_intel_store(bot)
    active_ssus: list[ScheduledSSU] = await bot.db.run(store.list_all_active_ssus)
    hook = auto_ssv_hook or getattr(bot, "trigger_scheduled_ssv", None)

    stats = {"reminders_30": 0, "reminders_5": 0, "triggered": 0, "rolled_weekly": 0}

    for ssu in active_ssus:
        try:
            guild_id = int(ssu.guild_id)
        except ValueError:
            continue
        guild = bot.get_guild(guild_id)
        if guild is None:
            continue

        cfg: GuildConfig | None = bot.config_store.get(guild_id)
        channel = _resolve_ssu_channel(bot, guild, cfg, ssu)
        delta = ssu.scheduled_at - ts_now
        ts_int = int(ssu.scheduled_at)

        # Due now -> trigger / roll forward
        if delta <= 0:
            if ssu.auto_ssv:
                if callable(hook):
                    try:
                        await hook(bot, guild, cfg, ssu)
                    except Exception:
                        logger.warning(
                            "Scheduled SSU auto_ssv hook failed for schedule %s (guild %s)",
                            ssu.id,
                            guild_id,
                            exc_info=True,
                        )
                elif channel is not None:
                    content, mentions = _ssu_ping_kwargs(ssu, cfg)
                    embed = discord.Embed(
                        title=f"🗳️ Scheduled SSU Vote — {ssu.title}",
                        description=(
                            f"The scheduled session **{ssu.title}** hosted by <@{ssu.host_id}> is ready to start!\n"
                            "Staff may now open or confirm the SSU vote."
                        ),
                        colour=resolve_embed_colour(cfg, DEFAULT_EMBED_ACCENT_COLOUR),
                        timestamp=datetime.fromtimestamp(ts_now, tz=timezone.utc),
                    )
                    embed.add_field(name="Host", value=f"<@{ssu.host_id}>", inline=True)
                    embed.add_field(name="Scheduled Time", value=f"<t:{ts_int}:F>", inline=True)
                    embed.set_footer(text=f"Schedule #{ssu.id} • Auto-SSV")
                    try:
                        send_kw: dict[str, Any] = {
                            "embed": embed,
                            "allowed_mentions": mentions,
                        }
                        if content:
                            send_kw["content"] = content
                        await channel.send(**send_kw)
                    except discord.HTTPException as exc:
                        logger.warning(
                            "Could not post auto-SSV announcement for schedule %s: %s",
                            ssu.id,
                            exc,
                        )
            elif channel is not None:
                content, mentions = _ssu_ping_kwargs(ssu, cfg)
                embed = discord.Embed(
                    title=f"🚀 Scheduled SSU Starting — {ssu.title}",
                    description=f"**{ssu.title}** hosted by <@{ssu.host_id}> is starting now!",
                    colour=resolve_embed_colour(cfg, discord.Colour.green()),
                    timestamp=datetime.fromtimestamp(ts_now, tz=timezone.utc),
                )
                embed.set_footer(text=f"Schedule #{ssu.id}")
                try:
                    send_kw = {"embed": embed, "allowed_mentions": mentions}
                    if content:
                        send_kw["content"] = content
                    await channel.send(**send_kw)
                except discord.HTTPException:
                    pass

            updated: ScheduledSSU | None = await bot.db.run(
                store.mark_ssu_triggered, ssu.id, now=ts_now
            )
            stats["triggered"] += 1
            if updated is not None and updated.recurrence == "weekly" and updated.status == "scheduled":
                stats["rolled_weekly"] += 1
                new_evt_id = await create_discord_scheduled_event_best_effort(
                    guild,
                    title=updated.title,
                    scheduled_at=updated.scheduled_at,
                    description=f"Weekly ER:LC SSU hosted by <@{updated.host_id}>",
                )
                if new_evt_id:
                    await bot.db.run(
                        store.update_scheduled_ssu_event_id, updated.id, new_evt_id
                    )
            continue

        # 5-minute countdown reminder
        if delta <= 5 * 60 and not ssu.reminder_5_sent:
            if channel is not None:
                content, mentions = _ssu_ping_kwargs(ssu, cfg)
                embed = discord.Embed(
                    title=f"⏰ SSU Starting in 5 Minutes — {ssu.title}",
                    description=(
                        f"**{ssu.title}** begins <t:{ts_int}:R> (<t:{ts_int}:t>)!\n"
                        f"Host: <@{ssu.host_id}>"
                    ),
                    colour=resolve_embed_colour(cfg, discord.Colour.gold()),
                    timestamp=datetime.fromtimestamp(ts_now, tz=timezone.utc),
                )
                embed.set_footer(text=f"Schedule #{ssu.id}")
                try:
                    send_kw = {"embed": embed, "allowed_mentions": mentions}
                    if content:
                        send_kw["content"] = content
                    await channel.send(**send_kw)
                except discord.HTTPException as exc:
                    logger.warning("Could not send 5m SSU reminder for #%s: %s", ssu.id, exc)
                    continue
            await bot.db.run(store.mark_ssu_reminder_sent, ssu.id, "5")
            stats["reminders_5"] += 1
            continue

        # 30-minute countdown reminder
        if delta <= 30 * 60 and not ssu.reminder_30_sent:
            if channel is not None:
                content, mentions = _ssu_ping_kwargs(ssu, cfg)
                embed = discord.Embed(
                    title=f"📅 SSU Starting in 30 Minutes — {ssu.title}",
                    description=(
                        f"**{ssu.title}** begins <t:{ts_int}:R> (<t:{ts_int}:F>).\n"
                        f"Host: <@{ssu.host_id}>"
                    ),
                    colour=resolve_embed_colour(cfg, DEFAULT_EMBED_ACCENT_COLOUR),
                    timestamp=datetime.fromtimestamp(ts_now, tz=timezone.utc),
                )
                embed.set_footer(text=f"Schedule #{ssu.id}")
                try:
                    send_kw = {"embed": embed, "allowed_mentions": mentions}
                    if content:
                        send_kw["content"] = content
                    await channel.send(**send_kw)
                except discord.HTTPException as exc:
                    logger.warning("Could not send 30m SSU reminder for #%s: %s", ssu.id, exc)
                    continue
            await bot.db.run(store.mark_ssu_reminder_sent, ssu.id, "30")
            stats["reminders_30"] += 1

    return stats


# ---------------------------------------------------------------------------
# 4. Slash Commands
# ---------------------------------------------------------------------------


def _can_manage_ssu(user: object, config: GuildConfig | None, bot: Any) -> bool:
    if is_mod_manager(user, config, bot=bot):
        return True
    if config is not None and isinstance(user, discord.Member):
        has_tiers = bool(
            config.mod_manager_role_ids
            or config.mod_manager_user_ids
            or config.admin_role_ids
            or config.admin_user_ids
            or config.mod_role_ids
            or config.mod_user_ids
        )
        if not has_tiers:
            return config.is_authorized(user)
    return False


def attach_erlc_history_command(
    erlc_group: app_commands.Group, bot: ErlcBot
) -> None:
    """Attach ``/erlc history <player> [days]`` onto an existing ``/erlc`` command group."""

    @erlc_group.command(
        name="history",
        description="Search archived ER:LC player history (joins, kills, commands, mod calls)",
    )
    @app_commands.describe(
        player="Roblox username or user ID to search",
        days="How many days back to search (1-30, default 30)",
    )
    async def erlc_history_cmd(
        interaction: discord.Interaction,
        player: str,
        days: app_commands.Range[int, 1, 30] = 30,
    ) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not config:
            await interaction.response.send_message(
                "This server is not configured yet. An admin can run `/setup`.",
                ephemeral=True,
            )
            return
        if not is_erlc_mod(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                "You are not authorized to view ER:LC player history.",
                ephemeral=True,
            )
            return

        cleaned_player = player.strip()
        if not cleaned_player:
            await interaction.response.send_message(
                "Please provide a Roblox username or user ID to search.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        store = get_erlc_intel_store(bot)
        entries: list[LogHistoryEntry] = await bot.db.run(
            store.query_player_history,
            interaction.guild.id,
            cleaned_player,
            days=days,
            limit=50,
        )

        if not entries:
            await interaction.edit_original_response(
                content=f"No ER:LC log history found matching `{cleaned_player}` in the last **{days}** day(s)."
            )
            return

        grouped: dict[str, list[LogHistoryEntry]] = defaultdict(list)
        for item in entries:
            grouped[item.feed].append(item)

        embed = discord.Embed(
            title=f"🔎 ER:LC Player History — {cleaned_player}",
            description=f"Showing **{len(entries)}** recent event(s) from the last **{days}** day(s).",
            colour=guild_embed_colour(bot, interaction.guild.id, DEFAULT_EMBED_ACCENT_COLOUR),
            timestamp=datetime.now(timezone.utc),
        )

        for feed_key in ("joinlogs", "killlogs", "commandlogs", "modcalls"):
            bucket = grouped.get(feed_key)
            if not bucket:
                continue
            emoji, label = _FEED_META[feed_key]
            lines: list[str] = []
            for ev in bucket[:8]:
                ts_int = int(ev.occurred_at)
                lines.append(f"• {ev.summary} (<t:{ts_int}:R>)")
            if len(bucket) > 8:
                lines.append(f"*…and {len(bucket) - 8} more*")
            embed.add_field(
                name=f"{emoji} {label} ({len(bucket)})",
                value="\n".join(lines)[:1024],
                inline=False,
            )

        await interaction.edit_original_response(embed=embed)


def build_ssu_schedule_group(bot: ErlcBot) -> app_commands.Group:
    """Build the ``/ssu`` slash command group (schedule, schedules, cancel, automation)."""
    ssu_group = app_commands.Group(
        name="ssu",
        description="Schedule ER:LC sessions and configure in-game automation",
        guild_only=True,
    )

    @ssu_group.command(
        name="schedule",
        description="Schedule an upcoming ER:LC SSU with reminders and optional weekly recurrence",
    )
    @app_commands.describe(
        title="Title for the scheduled session (e.g. Friday Night Patrol)",
        when="Relative time (60m, 2h, 1h30m) or UTC timestamp (YYYY-MM-DD HH:MM)",
        recurrence="Repeat schedule weekly or run once",
        auto_ssv="Automatically trigger an SSV announcement at start time",
        channel="Channel to post reminders and announcements (defaults to session channel)",
        ping_role="Optional role to ping for reminders",
    )
    @app_commands.choices(
        recurrence=[
            app_commands.Choice(name="One-time", value="none"),
            app_commands.Choice(name="Weekly", value="weekly"),
        ]
    )
    async def ssu_schedule_cmd(
        interaction: discord.Interaction,
        title: str,
        when: str,
        recurrence: str = "none",
        auto_ssv: bool = False,
        channel: discord.TextChannel | None = None,
        ping_role: discord.Role | None = None,
    ) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not _can_manage_ssu(interaction.user, config, bot):
            await interaction.response.send_message(
                "You are not authorized to schedule ER:LC sessions.",
                ephemeral=True,
            )
            return

        try:
            scheduled_ts = parse_ssu_schedule_time(when)
        except ValueError as exc:
            await interaction.response.send_message(str(exc), ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        store = get_erlc_intel_store(bot)
        target_channel_id = (
            channel.id
            if channel is not None
            else (
                config.session_channel_id or config.status_channel_id
                if config is not None
                else None
            )
        )
        role_id = ping_role.id if ping_role is not None else None

        discord_event_id = await create_discord_scheduled_event_best_effort(
            interaction.guild,
            title=title.strip()[:100],
            scheduled_at=scheduled_ts,
            description=f"Scheduled ER:LC SSU hosted by {interaction.user.display_name}",
        )

        record: ScheduledSSU = await bot.db.run(
            store.create_scheduled_ssu,
            interaction.guild.id,
            title,
            interaction.user.id,
            scheduled_ts,
            recurrence=recurrence,
            channel_id=target_channel_id,
            role_id=role_id,
            discord_event_id=discord_event_id,
            auto_ssv=auto_ssv,
        )

        ts_int = int(record.scheduled_at)
        embed = discord.Embed(
            title=f"📅 SSU Scheduled — {record.title}",
            colour=guild_embed_colour(bot, interaction.guild.id, DEFAULT_EMBED_ACCENT_COLOUR),
            timestamp=datetime.now(timezone.utc),
        )
        embed.add_field(name="Schedule ID", value=f"`#{record.id}`", inline=True)
        embed.add_field(name="Starts", value=f"<t:{ts_int}:F> (<t:{ts_int}:R>)", inline=True)
        embed.add_field(
            name="Recurrence",
            value="Weekly" if record.recurrence == "weekly" else "One-time",
            inline=True,
        )
        embed.add_field(
            name="Auto-SSV",
            value="Enabled" if record.auto_ssv else "Disabled",
            inline=True,
        )
        embed.add_field(
            name="Channel",
            value=f"<#{record.channel_id}>" if record.channel_id else "Default session channel",
            inline=True,
        )
        embed.add_field(
            name="Discord Event",
            value="Created ✅" if record.discord_event_id else "Skipped (no Manage Events perm)",
            inline=True,
        )
        await interaction.edit_original_response(embed=embed)

    @ssu_group.command(
        name="schedules",
        description="List upcoming scheduled ER:LC sessions",
    )
    async def ssu_schedules_cmd(interaction: discord.Interaction) -> None:
        assert interaction.guild is not None
        store = get_erlc_intel_store(bot)
        upcoming: list[ScheduledSSU] = await bot.db.run(
            store.list_upcoming_ssus, interaction.guild.id, limit=15
        )
        if not upcoming:
            await interaction.response.send_message(
                "No upcoming SSUs are currently scheduled.", ephemeral=True
            )
            return

        lines: list[str] = []
        for ssu in upcoming:
            ts_int = int(ssu.scheduled_at)
            badges: list[str] = []
            if ssu.recurrence == "weekly":
                badges.append("🔁 Weekly")
            if ssu.auto_ssv:
                badges.append("🗳️ Auto-SSV")
            badge_str = f" • {' '.join(badges)}" if badges else ""
            lines.append(
                f"**#{ssu.id} — {ssu.title}**\n"
                f"<t:{ts_int}:F> (<t:{ts_int}:R>) • Host: <@{ssu.host_id}>{badge_str}"
            )

        embed = discord.Embed(
            title=f"📅 Upcoming Scheduled SSUs ({len(upcoming)})",
            description="\n\n".join(lines)[:4096],
            colour=guild_embed_colour(bot, interaction.guild.id, DEFAULT_EMBED_ACCENT_COLOUR),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @ssu_group.command(
        name="cancel",
        description="Cancel a scheduled ER:LC session by ID",
    )
    @app_commands.describe(schedule_id="ID of the scheduled SSU to cancel")
    async def ssu_cancel_cmd(
        interaction: discord.Interaction,
        schedule_id: int,
    ) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if not _can_manage_ssu(interaction.user, config, bot):
            await interaction.response.send_message(
                "You are not authorized to cancel scheduled sessions.",
                ephemeral=True,
            )
            return

        store = get_erlc_intel_store(bot)
        cancelled: ScheduledSSU | None = await bot.db.run(
            store.cancel_scheduled_ssu, interaction.guild.id, schedule_id
        )
        if cancelled is None:
            await interaction.response.send_message(
                f"No active scheduled SSU found with ID `#{schedule_id}`.",
                ephemeral=True,
            )
            return

        if cancelled.discord_event_id:
            await delete_discord_scheduled_event_best_effort(
                interaction.guild, cancelled.discord_event_id
            )

        await interaction.response.send_message(
            f"✅ Cancelled scheduled SSU **#{cancelled.id} — {cancelled.title}**.",
            ephemeral=True,
        )

    @ssu_group.command(
        name="automation",
        description="View or update automated in-game hints and staff-ratio alerts",
    )
    @app_commands.describe(
        auto_hints="Enable or disable automated rotating in-game hints",
        hint_interval_minutes="Minutes between automated hints (1-1440)",
        hint_mode="Delivery style: hint (:h) or message (:m)",
        add_hint="Add a new hint message to the rotation",
        clear_hints="Clear all saved hint messages",
        staff_ratio_alerts="Enable or disable low staff-to-player ratio alerts",
        min_players="Minimum players online before alerting (1-100)",
        min_staff="Minimum staff required online (1-50)",
        alert_channel="Channel for staff-ratio alert embeds",
        alert_role="Optional role to ping on staff-ratio alerts",
        cooldown_minutes="Cooldown minutes between staff-ratio alerts (1-1440)",
    )
    async def ssu_automation_cmd(
        interaction: discord.Interaction,
        auto_hints: bool | None = None,
        hint_interval_minutes: app_commands.Range[int, 1, 1440] | None = None,
        hint_mode: Literal["hint", "message"] | None = None,
        add_hint: str | None = None,
        clear_hints: bool = False,
        staff_ratio_alerts: bool | None = None,
        min_players: app_commands.Range[int, 1, 100] | None = None,
        min_staff: app_commands.Range[int, 1, 50] | None = None,
        alert_channel: discord.TextChannel | None = None,
        alert_role: discord.Role | None = None,
        cooldown_minutes: app_commands.Range[int, 1, 1440] | None = None,
    ) -> None:
        assert interaction.guild is not None
        config = bot.config_store.get(interaction.guild.id)
        if config is None:
            await interaction.response.send_message(
                "This server is not configured yet. An admin can run `/setup`.",
                ephemeral=True,
            )
            return
        if not _can_manage_ssu(interaction.user, config, bot):
            await interaction.response.send_message(
                "You are not authorized to configure ER:LC automation.",
                ephemeral=True,
            )
            return

        changed = False
        if auto_hints is not None:
            setattr(config, "auto_hint_enabled", bool(auto_hints))
            changed = True
        if hint_interval_minutes is not None:
            setattr(config, "auto_hint_interval_minutes", int(hint_interval_minutes))
            changed = True
        if hint_mode is not None:
            setattr(config, "auto_hint_mode", hint_mode)
            changed = True

        existing_msgs = list(getattr(config, "auto_hint_messages", None) or [])
        if clear_hints:
            existing_msgs = []
            setattr(config, "auto_hint_messages", existing_msgs)
            changed = True
        if add_hint is not None:
            cleaned = _clean_single_line(add_hint)[:MAX_CONSOLE_MESSAGE_LEN]
            if cleaned:
                existing_msgs.append(cleaned)
                setattr(config, "auto_hint_messages", existing_msgs[:25])
                changed = True

        if staff_ratio_alerts is not None:
            setattr(config, "staff_ratio_alert_enabled", bool(staff_ratio_alerts))
            changed = True
        if min_players is not None:
            setattr(config, "staff_ratio_min_players", int(min_players))
            changed = True
        if min_staff is not None:
            setattr(config, "staff_ratio_min_staff", int(min_staff))
            changed = True
        if alert_channel is not None:
            setattr(config, "staff_ratio_alert_channel_id", alert_channel.id)
            changed = True
        if alert_role is not None:
            setattr(config, "staff_ratio_alert_role_id", alert_role.id)
            changed = True
        if cooldown_minutes is not None:
            setattr(config, "staff_ratio_cooldown_minutes", int(cooldown_minutes))
            changed = True

        if changed:
            await bot.config_store.save_async(interaction.guild.id)

        cur_join_pm_on = bool(getattr(config, "auto_join_pm_enabled", False))
        cur_join_pm_msg = (
            str(getattr(config, "auto_join_pm_message", "") or "").strip()
            or DEFAULT_AUTO_JOIN_PM_MESSAGE
        )
        cur_hints_on = bool(getattr(config, "auto_hint_enabled", False))
        cur_interval = int(getattr(config, "auto_hint_interval_minutes", 15) or 15)
        cur_mode = str(getattr(config, "auto_hint_mode", "hint") or "hint")
        cur_msgs: list[str] = list(getattr(config, "auto_hint_messages", None) or [])
        cur_ratio_on = bool(getattr(config, "staff_ratio_alert_enabled", False))
        cur_min_p = int(getattr(config, "staff_ratio_min_players", 10) or 10)
        cur_min_s = int(getattr(config, "staff_ratio_min_staff", 2) or 2)
        cur_ch_id = getattr(config, "staff_ratio_alert_channel_id", None)
        cur_role_id = getattr(config, "staff_ratio_alert_role_id", None)
        cur_cd = int(getattr(config, "staff_ratio_cooldown_minutes", 30) or 30)

        embed = discord.Embed(
            title="🤖 ER:LC Automation Settings" + (" (Updated)" if changed else ""),
            colour=guild_embed_colour(bot, interaction.guild.id, DEFAULT_EMBED_ACCENT_COLOUR),
        )
        msgs_preview = (
            "\n".join(f"{i + 1}. {m}" for i, m in enumerate(cur_msgs[:5]))
            if cur_msgs
            else "*None configured*"
        )
        embed.add_field(
            name="In-Game Welcome PM (On Join)",
            value=(
                f"Status: **{'Enabled' if cur_join_pm_on else 'Disabled'}**\n"
                f"Message: {cur_join_pm_msg[:300]}"
            ),
            inline=False,
        )
        embed.add_field(
            name="Auto-Hints",
            value=(
                f"Status: **{'Enabled' if cur_hints_on else 'Disabled'}**\n"
                f"Interval: **{cur_interval} min** • Mode: `{':m' if cur_mode == 'message' else ':h'}`\n"
                f"Messages ({len(cur_msgs)}):\n{msgs_preview}"
            )[:1024],
            inline=False,
        )
        embed.add_field(
            name="Staff-Ratio Alerts",
            value=(
                f"Status: **{'Enabled' if cur_ratio_on else 'Disabled'}**\n"
                f"Trigger: **≥ {cur_min_p}** players & **< {cur_min_s}** staff\n"
                f"Cooldown: **{cur_cd} min**\n"
                f"Channel: {f'<#{cur_ch_id}>' if cur_ch_id else 'Not set'} • "
                f"Ping: {f'<@&{cur_role_id}>' if cur_role_id else 'None'}"
            ),
            inline=False,
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    return ssu_group


# ---------------------------------------------------------------------------
# 5. Web Dashboard Console & Graphs
# ---------------------------------------------------------------------------


def _render_telemetry_svg(points: list[dict[str, Any]]) -> str:
    """Render an inline SVG area/line chart of player & queue telemetry."""
    width, height = 760, 220
    pad_l, pad_r, pad_t, pad_b = 38, 16, 18, 28
    plot_w = width - pad_l - pad_r
    plot_h = height - pad_t - pad_b

    if not points:
        return (
            f'<svg id="erlc-telemetry-svg" viewBox="0 0 {width} {height}" '
            'style="width:100%;height:220px;display:block;" role="img" '
            'aria-label="ER:LC player telemetry chart">'
            f'<rect x="{pad_l}" y="{pad_t}" width="{plot_w}" height="{plot_h}" '
            'rx="10" fill="rgba(255,255,255,0.02)" stroke="rgba(255,255,255,0.08)"/>'
            f'<text x="{width // 2}" y="{height // 2}" text-anchor="middle" '
            'fill="#a1a1aa" font-size="13">No telemetry snapshots recorded yet.</text>'
            "</svg>"
        )

    max_y = max(
        10,
        max(int(p["player_count"]) for p in points),
        max(int(p["queue_count"]) for p in points),
    )
    max_y = int(math.ceil(max_y / 5.0) * 5)
    n = len(points)

    def _x(i: int) -> float:
        if n == 1:
            return pad_l + plot_w / 2.0
        return pad_l + (i / (n - 1)) * plot_w

    def _y(val: float) -> float:
        return pad_t + plot_h - (max(0.0, min(val, float(max_y))) / float(max_y)) * plot_h

    player_coords = [(round(_x(i), 1), round(_y(p["player_count"]), 1)) for i, p in enumerate(points)]
    queue_coords = [(round(_x(i), 1), round(_y(p["queue_count"]), 1)) for i, p in enumerate(points)]
    staff_coords = [(round(_x(i), 1), round(_y(p["staff_count"]), 1)) for i, p in enumerate(points)]

    player_line = " ".join(f"{x},{y}" for x, y in player_coords)
    queue_line = " ".join(f"{x},{y}" for x, y in queue_coords)
    staff_line = " ".join(f"{x},{y}" for x, y in staff_coords)
    area_d = (
        f"M {player_coords[0][0]},{pad_t + plot_h} "
        + " ".join(f"L {x},{y}" for x, y in player_coords)
        + f" L {player_coords[-1][0]},{pad_t + plot_h} Z"
    )

    grid_lines: list[str] = []
    for step in range(5):
        val = round(max_y * (1 - step / 4))
        gy = round(pad_t + (step / 4) * plot_h, 1)
        grid_lines.append(
            f'<line x1="{pad_l}" y1="{gy}" x2="{width - pad_r}" y2="{gy}" '
            'stroke="rgba(255,255,255,0.07)" stroke-dasharray="3,4"/>'
            f'<text x="{pad_l - 8}" y="{gy + 4}" text-anchor="end" fill="#6e6e7a" font-size="10">{val}</text>'
        )

    first_lbl = datetime.fromtimestamp(points[0]["recorded_at"], tz=timezone.utc).strftime("%H:%M UTC")
    last_lbl = datetime.fromtimestamp(points[-1]["recorded_at"], tz=timezone.utc).strftime("%H:%M UTC")

    return (
        f'<svg id="erlc-telemetry-svg" viewBox="0 0 {width} {height}" '
        'style="width:100%;height:220px;display:block;" role="img" '
        'aria-label="ER:LC player and queue telemetry chart">'
        '<defs><linearGradient id="erlcPlayersGrad" x1="0" y1="0" x2="0" y2="1">'
        '<stop offset="0%" stop-color="#34d399" stop-opacity="0.32"/>'
        '<stop offset="100%" stop-color="#34d399" stop-opacity="0.01"/>'
        "</linearGradient></defs>"
        + "".join(grid_lines)
        + f'<path d="{area_d}" fill="url(#erlcPlayersGrad)"/>'
        + f'<polyline fill="none" stroke="#34d399" stroke-width="2.2" points="{player_line}"/>'
        + f'<polyline fill="none" stroke="#f0b232" stroke-width="1.8" stroke-dasharray="4,3" points="{queue_line}"/>'
        + f'<polyline fill="none" stroke="#60a5fa" stroke-width="1.6" points="{staff_line}"/>'
        + f'<text x="{pad_l}" y="{height - 6}" fill="#6e6e7a" font-size="10" data-ts="{int(points[0]["recorded_at"])}" data-fmt="short">{html.escape(first_lbl)}</text>'
        + f'<text x="{width - pad_r}" y="{height - 6}" text-anchor="end" fill="#6e6e7a" font-size="10" data-ts="{int(points[-1]["recorded_at"])}" data-fmt="short">{html.escape(last_lbl)}</text>'
        + "</svg>"
    )


def _json_err(status: int, message: str) -> web.Response:
    return web.json_response({"ok": False, "error": message}, status=status)


def register_erlc_intel_routes(
    server: TicketDashboardServer, app: web.Application
) -> None:
    """Mount ER:LC Intelligence web console page and authenticated JSON APIs on *app*."""
    from erlc_bot.dashboard import (
        _layout_page,
        list_guild_selectable_roles,
        list_guild_text_channels,
        render_channel_select_options,
        render_role_select_options,
    )

    async def _authorize_erlc_staff(
        request: web.Request,
        *,
        is_api: bool,
        require_csrf: bool = False,
        submitted_csrf: str = "",
    ) -> tuple[
        DashboardSession | None,
        discord.Guild | None,
        discord.Member | None,
        GuildConfig | None,
        web.StreamResponse | None,
    ]:
        session = await server._get_session_async(request)
        if session is None:
            if is_api:
                return None, None, None, None, _json_err(401, "Authentication required.")
            next_url = quote(request.path, safe="")
            raise web.HTTPFound(f"/auth/login?next={next_url}")

        try:
            guild_id = int(request.match_info["guild_id"])
        except (KeyError, ValueError):
            if is_api:
                return None, None, None, None, _json_err(404, "Server not found.")
            raise web.HTTPNotFound(text="Server not found.")

        oauth_guild = next(
            (g for g in session.guilds if str(g.get("id")) == str(guild_id)),
            None,
        )
        guild = server.bot.get_guild(guild_id)
        owner_override = is_bot_owner(session.user_id, server.bot)
        if guild is None or (oauth_guild is None and not owner_override):
            if is_api:
                return None, None, None, None, _json_err(404, "Server not found.")
            body = (
                '<div class="alert">Server not found, or you do not have access to it.</div>'
                '<a class="btn btn-ghost" href="/dashboard">← Back to Servers</a>'
            )
            return (
                None,
                None,
                None,
                None,
                web.Response(
                    status=404,
                    text=_layout_page(
                        title="Server Not Found",
                        body_html=body,
                        session=session,
                        is_owner=server._is_owner_session(session),
                    ),
                    content_type="text/html",
                ),
            )

        license_gate = getattr(server.bot, "license", None)
        if license_gate is not None:
            decision = license_gate.check_guild_access(guild_id, feature="dashboard")
            if not decision.allowed:
                if is_api:
                    return None, None, None, None, _json_err(403, decision.reason)
                body = (
                    f'<div class="alert">{html.escape(decision.reason)}</div>'
                    '<a class="btn btn-ghost" href="/dashboard">← Back to Servers</a>'
                )
                return (
                    None,
                    None,
                    None,
                    None,
                    web.Response(
                        status=403,
                        text=_layout_page(
                            title="Dashboard Disabled",
                            body_html=body,
                            session=session,
                            is_owner=server._is_owner_session(session),
                        ),
                        content_type="text/html",
                    ),
                )

        config = server.bot.config_store.get(guild.id)
        is_admin, is_staff, _ = await server._allowed_categories_for_user_async(
            guild, session.user_id, oauth_guild
        )
        member, _ = await server._resolve_guild_member(guild, session.user_id)
        has_erlc_mod = bool(
            member is not None and config is not None and is_erlc_mod(member, config, bot=server.bot)
        )

        if not (owner_override or is_admin or is_staff or has_erlc_mod):
            if is_api:
                return (
                    None,
                    None,
                    None,
                    None,
                    _json_err(403, "Staff permissions are required to access the ER:LC console."),
                )
            body = (
                '<div class="alert">Staff permissions are required to access the ER:LC Intelligence Console.</div>'
                f'<a class="btn btn-ghost" href="/dashboard/{guild.id}">← Back to Dashboard</a>'
            )
            return (
                None,
                None,
                None,
                None,
                web.Response(
                    status=403,
                    text=_layout_page(
                        title="Access Denied",
                        body_html=body,
                        session=session,
                        is_owner=server._is_owner_session(session),
                    ),
                    content_type="text/html",
                ),
            )

        if require_csrf:
            token = (submitted_csrf or request.headers.get("X-CSRF-Token", "")).strip()
            if not token or not hmac.compare_digest(token, session.csrf_token):
                return None, None, None, None, _json_err(403, "Invalid CSRF token.")

        return session, guild, member, config, None

    async def handle_erlc_console_page(request: web.Request) -> web.StreamResponse:
        session, guild, _member, config, err_resp = await _authorize_erlc_staff(
            request, is_api=False
        )
        if err_resp is not None:
            return err_resp
        assert session is not None and guild is not None

        store = get_erlc_intel_store(server.bot)
        points_24h: list[dict[str, Any]] = await server.bot.db.run(
            store.get_telemetry_series, guild.id, 24
        )
        stats_24h = summarize_telemetry_series(points_24h)
        upcoming_ssus: list[ScheduledSSU] = await server.bot.db.run(
            store.list_upcoming_ssus, guild.id, limit=15
        )

        live_data: dict[str, Any] | None = None
        if config is not None and config.has_credentials():
            erlc_client = _get_erlc_client(server.bot)
            if erlc_client is not None:
                live_data = await erlc_client.fetch_server_status(
                    config.resolve_authorization(), config.server_key, use_cache=True
                )

        server_name = config.resolve_server_name(live_data) if config is not None else guild.name
        raw_players = live_data.get("Players") if isinstance(live_data, dict) else []
        online_players = [p for p in raw_players if isinstance(p, dict)] if isinstance(raw_players, list) else []
        cur_players = int((live_data or {}).get("CurrentPlayers") or len(online_players))
        max_players = max(60, int((live_data or {}).get("MaxPlayers") or 60))
        queue_list = (live_data or {}).get("Queue")
        queue_count = len(queue_list) if isinstance(queue_list, list) else 0
        staff_count = count_staff_players(live_data) if isinstance(live_data, dict) else 0

        player_rows_html: list[str] = []
        for p in online_players:
            raw_p = str(p.get("Player") or "Unknown")
            uname, uid = raw_p.rsplit(":", 1) if ":" in raw_p else (raw_p, "")
            team = str(p.get("Team") or "Civilian")
            perm = str(p.get("Permission") or "Normal")
            callsign = str(p.get("Callsign") or "").strip()
            safe_u = html.escape(uname)
            uid_badge = f' <span class="muted mono" style="font-size:12px;">({html.escape(uid)})</span>' if uid else ""
            perm_pill = (
                f'<span class="pill pill-accent">{html.escape(perm)}</span>'
                if perm in STAFF_PERMISSIONS
                else f'<span class="pill">{html.escape(perm)}</span>'
            )
            player_rows_html.append(
                f"<tr>"
                f"<td><strong>{safe_u}</strong>{uid_badge}</td>"
                f"<td>{html.escape(team)}</td>"
                f"<td>{perm_pill}</td>"
                f'<td class="mono">{html.escape(callsign or "—")}</td>'
                f'<td style="white-space:nowrap;display:flex;gap:6px;">'
                f'<button type="button" class="btn btn-sm btn-ghost" data-quick-action="pm" data-target="{safe_u}">PM</button>'
                f'<button type="button" class="btn btn-sm btn-ghost" data-quick-action="kick" data-target="{safe_u}">Kick</button>'
                f"</td></tr>"
            )

        players_table_html = (
            f"""
            <div class="table-wrap">
              <table>
                <thead><tr><th>Player</th><th>Team</th><th>Role</th><th>Callsign</th><th>Actions</th></tr></thead>
                <tbody>{"".join(player_rows_html)}</tbody>
              </table>
            </div>
            """
            if player_rows_html
            else '<div class="empty">No players currently online (or ER:LC server is offline).</div>'
        )

        guild_channels = list_guild_text_channels(guild)
        guild_roles = list_guild_selectable_roles(guild)
        channel_name_map = {str(cid): cname for cid, cname in guild_channels}
        role_name_map = {str(rid): rname for rid, rname in guild_roles}
        ssu_channel_opts = render_channel_select_options(
            guild_channels, None, none_label="(Default session channel)"
        )
        ssu_role_opts = render_role_select_options(
            guild_roles, None, none_label="(Default ping roles)"
        )

        ssu_rows_html: list[str] = []
        for ssu in upcoming_ssus:
            dt_str = datetime.fromtimestamp(ssu.scheduled_at, tz=timezone.utc).strftime(
                "%Y-%m-%d %H:%M UTC"
            )
            rec_pill = (
                '<span class="pill pill-accent">Weekly</span>'
                if ssu.recurrence == "weekly"
                else '<span class="pill">One-time</span>'
            )
            ssv_pill = '<span class="pill pill-open">Auto-SSV</span>' if ssu.auto_ssv else ""
            if ssu.channel_id and ssu.channel_id in channel_name_map:
                ch_label = f"#{channel_name_map[ssu.channel_id]}"
            elif ssu.channel_id:
                ch_label = "Saved channel"
            else:
                ch_label = "Default channel"
            if ssu.role_id and ssu.role_id in role_name_map:
                role_label = f"@{role_name_map[ssu.role_id]}"
            elif ssu.role_id:
                role_label = "Saved role"
            else:
                role_label = "Default ping"
            ssu_rows_html.append(
                f'<tr data-ssu-row="{ssu.id}">'
                f'<td class="mono">#{ssu.id}</td>'
                f"<td><strong>{html.escape(ssu.title)}</strong></td>"
                f'<td class="mono"><time data-ts="{int(ssu.scheduled_at)}" data-fmt="datetime">{html.escape(dt_str)}</time></td>'
                f'<td class="muted">{html.escape(ch_label)} · {html.escape(role_label)}</td>'
                f"<td>{rec_pill} {ssv_pill}</td>"
                f'<td><button type="button" class="btn btn-sm btn-danger" data-cancel-ssu="{ssu.id}">Cancel</button></td>'
                f"</tr>"
            )
        ssus_html = (
            f"""
            <div class="table-wrap" id="erlc-ssu-table-wrap">
              <table>
                <thead><tr><th>ID</th><th>Session</th><th>Scheduled <span data-local-tz-label="1">(Local)</span></th><th>Channel / Ping</th><th>Options</th><th>Actions</th></tr></thead>
                <tbody id="erlc-ssu-tbody">{"".join(ssu_rows_html)}</tbody>
              </table>
            </div>
            """
            if ssu_rows_html
            else '<div class="empty" id="erlc-ssu-empty">No upcoming scheduled SSUs. Schedule one below or use <code>/ssu schedule</code> in Discord.</div>'
        )

        chart_svg = _render_telemetry_svg(points_24h)
        bootstrap_json = safe_json(
            {
                "guildId": str(guild.id),
                "csrfToken": session.csrf_token,
                "initialRange": "24h",
                "channelNames": channel_name_map,
                "roleNames": role_name_map,
            }
        )

        body = f"""
        <div style="display:flex;flex-direction:column;gap:22px;">
          <div class="section-head" style="margin-top:0;">
            <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap;">
              <a class="meta-pill" href="/dashboard/{guild.id}">← Back to Dashboard</a>
              <h1 style="margin:0;font-size:22px;">ER:LC Intelligence Console — {html.escape(server_name)}</h1>
            </div>
            <span class="pill {"pill-open" if cur_players > 0 else ""}">{cur_players} / {max_players} Online</span>
          </div>

          <div class="stats-grid">
            <div class="stat-card"><div class="stat-label">Players Online</div><div class="stat-value">{cur_players} / {max_players}</div></div>
            <div class="stat-card"><div class="stat-label">Staff In-Game</div><div class="stat-value">{staff_count}</div></div>
            <div class="stat-card"><div class="stat-label">Join Queue</div><div class="stat-value">{queue_count}</div></div>
            <div class="stat-card"><div class="stat-label">Peak Players (Selected)</div><div class="stat-value" id="kpi-peak-players">{stats_24h["peak_players"]}</div></div>
          </div>

          <div class="card">
            <div class="section-head" style="margin:0 0 12px 0;">
              <div>
                <h2 style="margin:0;">Player &amp; Queue Telemetry</h2>
                <div class="muted" style="font-size:12.5px;margin-top:4px;">
                  <span style="color:#34d399;">● Players</span> &nbsp;
                  <span style="color:#f0b232;">● Queue</span> &nbsp;
                  <span style="color:#60a5fa;">● Staff</span> &nbsp;·&nbsp;
                  Avg: <strong id="kpi-avg-players">{stats_24h["avg_players"]}</strong> ·
                  Peak Queue: <strong id="kpi-peak-queue">{stats_24h["peak_queue"]}</strong>
                </div>
              </div>
              <div style="display:flex;gap:8px;">
                <button type="button" class="btn btn-sm btn-primary" data-range-btn="24h">24 Hours</button>
                <button type="button" class="btn btn-sm btn-ghost" data-range-btn="7d">7 Days</button>
              </div>
            </div>
            <div id="erlc-chart-wrap">{chart_svg}</div>
          </div>

          <div class="card">
            <div class="section-head" style="margin:0 0 12px 0;">
              <h2 style="margin:0;">Quick Action Console</h2>
              <span class="muted" style="font-size:12.5px;">Allowlisted commands only (:hint, :m, :pm, :kick) — every action is audited</span>
            </div>
            <div id="erlc-action-banner" class="alert" style="display:none;margin-bottom:12px;"></div>
            <form id="erlc-action-form" method="post" action="/api/dashboard/{guild.id}/erlc/action" style="display:flex;flex-direction:column;gap:12px;">
              <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
              <div class="form-grid">
                <div class="field">
                  <label for="erlc-action-select">Action</label>
                  <select class="input" id="erlc-action-select" name="action">
                    <option value="hint">Hint (:h)</option>
                    <option value="message">Announcement (:m)</option>
                    <option value="pm">Private Message (:pm)</option>
                    <option value="kick">Kick Player (:kick)</option>
                  </select>
                </div>
                <div class="field">
                  <label for="erlc-target-input">Target Player (for :pm / :kick)</label>
                  <input class="input" id="erlc-target-input" name="target" type="text" placeholder="Roblox username or user ID" maxlength="32">
                </div>
                <div class="field" style="grid-column:1 / -1;">
                  <label for="erlc-message-input">Message / Reason</label>
                  <input class="input" id="erlc-message-input" name="message" type="text" placeholder="Enter hint, announcement, PM, or kick reason..." maxlength="{MAX_CONSOLE_MESSAGE_LEN}">
                </div>
              </div>
              <div>
                <button class="btn btn-primary" type="submit">Execute Action</button>
              </div>
            </form>
          </div>

          <div class="card">
            <div class="section-head" style="margin:0 0 12px 0;">
              <h2 style="margin:0;">Live Online Players ({len(online_players)})</h2>
            </div>
            {players_table_html}
          </div>

          <div class="card">
            <div class="section-head" style="margin:0 0 12px 0;">
              <h2 style="margin:0;">Player History Search</h2>
            </div>
            <form id="erlc-history-form" style="display:flex;gap:10px;flex-wrap:wrap;margin-bottom:12px;">
              <input class="input" id="erlc-history-player" type="search" placeholder="Search Roblox username or ID..." style="flex:1;min-width:200px;" required>
              <select class="input" id="erlc-history-days" style="width:auto;">
                <option value="7">Last 7 days</option>
                <option value="14">Last 14 days</option>
                <option value="30" selected>Last 30 days</option>
              </select>
              <button class="btn btn-primary btn-sm" type="submit">Search History</button>
            </form>
            <div id="erlc-history-results" class="muted" style="font-size:13px;">Enter a Roblox username to inspect archived joins, kills, commands, and mod calls.</div>
          </div>

          <div class="card">
            <div class="section-head" style="margin:0 0 12px 0;">
              <h2 style="margin:0;">Schedule SSU</h2>
              <span class="muted" style="font-size:12.5px;">Creates automatic 30m/5m reminders and a Discord Scheduled Event when permitted</span>
            </div>
            <div id="erlc-ssu-banner" class="alert" style="display:none;margin-bottom:12px;"></div>
            <form id="erlc-ssu-form" method="post" action="/api/dashboard/{guild.id}/erlc/schedules" style="display:flex;flex-direction:column;gap:12px;">
              <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
              <div class="form-grid">
                <div class="field">
                  <label for="erlc-ssu-title">Session Title</label>
                  <input class="input" id="erlc-ssu-title" name="title" type="text" placeholder="Friday Night Patrol" maxlength="120" required>
                </div>
                <div class="field">
                  <label for="erlc-ssu-when">When <span data-local-tz-label="1">(Local)</span> — relative (60m, 2h) or pick date/time</label>
                  <div style="display:flex;gap:8px;flex-wrap:wrap;">
                    <input class="input" id="erlc-ssu-dt" type="datetime-local" style="flex:1;min-width:190px;" aria-label="Local date and time">
                    <input class="input" id="erlc-ssu-when" name="when" type="text" placeholder="or 60m / 2h" maxlength="64" style="flex:1;min-width:130px;">
                  </div>
                </div>
                <div class="field">
                  <label for="erlc-ssu-recurrence">Recurrence</label>
                  <select class="input" id="erlc-ssu-recurrence" name="recurrence">
                    <option value="none">One-time</option>
                    <option value="weekly">Weekly</option>
                  </select>
                </div>
                <div class="field">
                  <label for="erlc-ssu-channel">Announcement Channel</label>
                  <select class="input" id="erlc-ssu-channel" name="channel_id">
                    {ssu_channel_opts}
                  </select>
                </div>
                <div class="field">
                  <label for="erlc-ssu-role">Ping Role</label>
                  <select class="input" id="erlc-ssu-role" name="role_id">
                    {ssu_role_opts}
                  </select>
                </div>
              </div>
              <div class="checks">
                <label><input type="checkbox" id="erlc-ssu-auto-ssv" name="auto_ssv" value="1"> Auto-SSV (trigger SSV announcement at start time)</label>
              </div>
              <div>
                <button class="btn btn-primary" type="submit">Schedule SSU</button>
              </div>
            </form>
          </div>

          <div class="card">
            <div class="section-head" style="margin:0 0 12px 0;">
              <h2 style="margin:0;">Upcoming Scheduled SSUs (<span id="erlc-ssu-count">{len(upcoming_ssus)}</span>)</h2>
            </div>
            <div id="erlc-ssu-list">{ssus_html}</div>
          </div>
        </div>

        <script>
        (function() {{
          const CFG = {bootstrap_json};
          const chartWrap = document.getElementById("erlc-chart-wrap");
          const rangeBtns = document.querySelectorAll("[data-range-btn]");
          const peakPlayersEl = document.getElementById("kpi-peak-players");
          const avgPlayersEl = document.getElementById("kpi-avg-players");
          const peakQueueEl = document.getElementById("kpi-peak-queue");

          function renderSvg(points) {{
            const W = 760, H = 220, pL = 38, pR = 16, pT = 18, pB = 28;
            const pw = W - pL - pR, ph = H - pT - pB;
            if (!points || !points.length) {{
              chartWrap.innerHTML = '<div class="empty">No telemetry snapshots for this range yet.</div>';
              return;
            }}
            let maxY = 10;
            for (const pt of points) {{
              maxY = Math.max(maxY, pt.player_count || 0, pt.queue_count || 0);
            }}
            maxY = Math.ceil(maxY / 5) * 5;
            const n = points.length;
            const gx = (i) => n === 1 ? pL + pw / 2 : pL + (i / (n - 1)) * pw;
            const gy = (v) => pT + ph - (Math.max(0, Math.min(v, maxY)) / maxY) * ph;
            const pCoords = points.map((pt, i) => [gx(i).toFixed(1), gy(pt.player_count || 0).toFixed(1)]);
            const qCoords = points.map((pt, i) => [gx(i).toFixed(1), gy(pt.queue_count || 0).toFixed(1)]);
            const sCoords = points.map((pt, i) => [gx(i).toFixed(1), gy(pt.staff_count || 0).toFixed(1)]);
            const areaD = "M " + pCoords[0][0] + "," + (pT + ph) + " " + pCoords.map(c => "L " + c[0] + "," + c[1]).join(" ") + " L " + pCoords[pCoords.length - 1][0] + "," + (pT + ph) + " Z";
            let grid = "";
            for (let s = 0; s < 5; s++) {{
              const val = Math.round(maxY * (1 - s / 4));
              const y = (pT + (s / 4) * ph).toFixed(1);
              grid += '<line x1="' + pL + '" y1="' + y + '" x2="' + (W - pR) + '" y2="' + y + '" stroke="rgba(255,255,255,0.07)" stroke-dasharray="3,4"/>';
              grid += '<text x="' + (pL - 8) + '" y="' + (parseFloat(y) + 4) + '" text-anchor="end" fill="#6e6e7a" font-size="10">' + val + '</text>';
            }}
            const fmtTime = (ts) => window.vectorFormatLocalTime
              ? window.vectorFormatLocalTime(ts, "short")
              : new Date(ts * 1000).toLocaleString(undefined, {{ month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }});
            chartWrap.innerHTML =
              '<svg id="erlc-telemetry-svg" viewBox="0 0 ' + W + ' ' + H + '" style="width:100%;height:220px;display:block;">' +
              '<defs><linearGradient id="erlcPlayersGrad" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#34d399" stop-opacity="0.32"/><stop offset="100%" stop-color="#34d399" stop-opacity="0.01"/></linearGradient></defs>' +
              grid +
              '<path d="' + areaD + '" fill="url(#erlcPlayersGrad)"/>' +
              '<polyline fill="none" stroke="#34d399" stroke-width="2.2" points="' + pCoords.map(c => c.join(",")).join(" ") + '"/>' +
              '<polyline fill="none" stroke="#f0b232" stroke-width="1.8" stroke-dasharray="4,3" points="' + qCoords.map(c => c.join(",")).join(" ") + '"/>' +
              '<polyline fill="none" stroke="#60a5fa" stroke-width="1.6" points="' + sCoords.map(c => c.join(",")).join(" ") + '"/>' +
              '<text x="' + pL + '" y="' + (H - 6) + '" fill="#6e6e7a" font-size="10">' + fmtTime(points[0].recorded_at) + '</text>' +
              '<text x="' + (W - pR) + '" y="' + (H - 6) + '" text-anchor="end" fill="#6e6e7a" font-size="10">' + fmtTime(points[points.length - 1].recorded_at) + '</text>' +
              '</svg>';
          }}

          rangeBtns.forEach(btn => {{
            btn.addEventListener("click", async () => {{
              const range = btn.getAttribute("data-range-btn") || "24h";
              rangeBtns.forEach(b => {{
                b.className = b === btn ? "btn btn-sm btn-primary" : "btn btn-sm btn-ghost";
              }});
              try {{
                const resp = await fetch("/api/dashboard/" + CFG.guildId + "/erlc/telemetry?range=" + encodeURIComponent(range));
                if (!resp.ok) return;
                const data = await resp.json();
                renderSvg(data.snapshots || []);
                if (data.stats) {{
                  if (peakPlayersEl) peakPlayersEl.textContent = String(data.stats.peak_players ?? 0);
                  if (avgPlayersEl) avgPlayersEl.textContent = String(data.stats.avg_players ?? 0);
                  if (peakQueueEl) peakQueueEl.textContent = String(data.stats.peak_queue ?? 0);
                }}
              }} catch (_) {{}}
            }});
          }});

          document.querySelectorAll("[data-quick-action]").forEach(btn => {{
            btn.addEventListener("click", () => {{
              const act = btn.getAttribute("data-quick-action");
              const tgt = btn.getAttribute("data-target");
              const sel = document.getElementById("erlc-action-select");
              const inp = document.getElementById("erlc-target-input");
              const msg = document.getElementById("erlc-message-input");
              if (sel && act) sel.value = act;
              if (inp && tgt) inp.value = tgt;
              if (msg) msg.focus();
            }});
          }});

          const actionForm = document.getElementById("erlc-action-form");
          const banner = document.getElementById("erlc-action-banner");
          if (actionForm) {{
            actionForm.addEventListener("submit", async (ev) => {{
              ev.preventDefault();
              const payload = {{
                action: document.getElementById("erlc-action-select").value,
                target: document.getElementById("erlc-target-input").value,
                message: document.getElementById("erlc-message-input").value,
                csrf_token: CFG.csrfToken
              }};
              try {{
                const resp = await fetch("/api/dashboard/" + CFG.guildId + "/erlc/action", {{
                  method: "POST",
                  headers: {{
                    "Content-Type": "application/json",
                    "X-CSRF-Token": CFG.csrfToken
                  }},
                  body: JSON.stringify(payload)
                }});
                const data = await resp.json();
                banner.style.display = "block";
                if (resp.ok && data.ok) {{
                  banner.className = "alert alert-ok";
                  banner.textContent = "Executed " + data.command;
                  document.getElementById("erlc-message-input").value = "";
                }} else {{
                  banner.className = "alert";
                  banner.textContent = data.error || "Command execution failed.";
                }}
              }} catch (_) {{
                banner.style.display = "block";
                banner.className = "alert";
                banner.textContent = "Network error while executing command.";
              }}
            }});
          }}

          const histForm = document.getElementById("erlc-history-form");
          const histResults = document.getElementById("erlc-history-results");
          if (histForm) {{
            histForm.addEventListener("submit", async (ev) => {{
              ev.preventDefault();
              const player = document.getElementById("erlc-history-player").value.trim();
              const days = document.getElementById("erlc-history-days").value;
              if (!player) return;
              histResults.textContent = "Searching...";
              try {{
                const resp = await fetch(
                  "/api/dashboard/" + CFG.guildId + "/erlc/history?player=" +
                  encodeURIComponent(player) + "&days=" + encodeURIComponent(days)
                );
                const data = await resp.json();
                if (!resp.ok) {{
                  histResults.textContent = data.error || "Search failed.";
                  return;
                }}
                const entries = data.entries || [];
                histResults.textContent = "";
                if (!entries.length) {{
                  histResults.textContent = "No matching events found.";
                  return;
                }}
                const ul = document.createElement("ul");
                ul.style.cssText = "list-style:none;padding:0;margin:0;display:flex;flex-direction:column;gap:8px;";
                for (const item of entries) {{
                  const li = document.createElement("li");
                  li.style.cssText = "padding:8px 10px;border-radius:10px;background:rgba(255,255,255,0.03);border:1px solid var(--border);";
                  const ts = window.vectorFormatLocalTime
                    ? window.vectorFormatLocalTime(item.occurred_at || 0, "datetime-sec")
                    : new Date((item.occurred_at || 0) * 1000).toLocaleString(undefined, {{ year: "numeric", month: "short", day: "numeric", hour: "numeric", minute: "2-digit", second: "2-digit", timeZoneName: "short" }});
                  li.textContent = "[" + item.feed + "] " + item.summary + " — " + ts;
                  ul.appendChild(li);
                }}
                histResults.appendChild(ul);
              }} catch (_) {{
                histResults.textContent = "Failed to load player history.";
              }}
            }});
          }}

          const ssuForm = document.getElementById("erlc-ssu-form");
          const ssuBanner = document.getElementById("erlc-ssu-banner");
          const ssuList = document.getElementById("erlc-ssu-list");
          const ssuCount = document.getElementById("erlc-ssu-count");

          function updateSsuCount() {{
            if (!ssuCount) return;
            const rows = document.querySelectorAll("[data-ssu-row]");
            ssuCount.textContent = String(rows.length);
            if (!rows.length && ssuList) {{
              ssuList.innerHTML = '<div class="empty" id="erlc-ssu-empty">No upcoming scheduled SSUs. Schedule one above or use <code>/ssu schedule</code> in Discord.</div>';
            }}
          }}

          function ensureSsuTbody() {{
            let tbody = document.getElementById("erlc-ssu-tbody");
            if (tbody) return tbody;
            if (!ssuList) return null;
            ssuList.innerHTML =
              '<div class="table-wrap" id="erlc-ssu-table-wrap"><table>' +
              '<thead><tr><th>ID</th><th>Session</th><th>Scheduled <span data-local-tz-label="1">(Local)</span></th><th>Channel / Ping</th><th>Options</th><th>Actions</th></tr></thead>' +
              '<tbody id="erlc-ssu-tbody"></tbody></table></div>';
            return document.getElementById("erlc-ssu-tbody");
          }}

          async function cancelSchedule(schedId, rowEl) {{
            try {{
              const resp = await fetch("/api/dashboard/" + CFG.guildId + "/erlc/schedules/" + encodeURIComponent(schedId), {{
                method: "DELETE",
                headers: {{ "X-CSRF-Token": CFG.csrfToken }}
              }});
              const data = await resp.json();
              if (ssuBanner) ssuBanner.style.display = "block";
              if (resp.ok && data.ok) {{
                if (rowEl) rowEl.remove();
                updateSsuCount();
                if (ssuBanner) {{
                  ssuBanner.className = "alert alert-ok";
                  ssuBanner.textContent = "Cancelled scheduled SSU #" + schedId + ".";
                }}
              }} else if (ssuBanner) {{
                ssuBanner.className = "alert";
                ssuBanner.textContent = data.error || "Failed to cancel scheduled SSU.";
              }}
            }} catch (_) {{
              if (ssuBanner) {{
                ssuBanner.style.display = "block";
                ssuBanner.className = "alert";
                ssuBanner.textContent = "Network error while cancelling scheduled SSU.";
              }}
            }}
          }}

          function bindCancelButton(btn) {{
            btn.addEventListener("click", () => {{
              const sid = btn.getAttribute("data-cancel-ssu");
              if (!sid) return;
              cancelSchedule(sid, btn.closest("[data-ssu-row]"));
            }});
          }}

          document.querySelectorAll("[data-cancel-ssu]").forEach(bindCancelButton);

          if (ssuForm) {{
            const ssuDtEl = document.getElementById("erlc-ssu-dt");
            const ssuWhenEl = document.getElementById("erlc-ssu-when");
            ssuForm.addEventListener("submit", async (ev) => {{
              ev.preventDefault();
              let whenVal = ssuWhenEl ? ssuWhenEl.value.trim() : "";
              if (!whenVal && ssuDtEl && ssuDtEl.value) {{
                const localDate = new Date(ssuDtEl.value);
                if (!Number.isNaN(localDate.getTime())) {{
                  whenVal = localDate.toISOString();
                }}
              }}
              const payload = {{
                title: document.getElementById("erlc-ssu-title").value,
                when: whenVal,
                recurrence: document.getElementById("erlc-ssu-recurrence").value,
                channel_id: document.getElementById("erlc-ssu-channel").value,
                role_id: document.getElementById("erlc-ssu-role").value,
                auto_ssv: document.getElementById("erlc-ssu-auto-ssv").checked,
                csrf_token: CFG.csrfToken
              }};
              try {{
                const resp = await fetch("/api/dashboard/" + CFG.guildId + "/erlc/schedules", {{
                  method: "POST",
                  headers: {{
                    "Content-Type": "application/json",
                    "X-CSRF-Token": CFG.csrfToken
                  }},
                  body: JSON.stringify(payload)
                }});
                const data = await resp.json();
                if (ssuBanner) ssuBanner.style.display = "block";
                if (resp.ok && data.ok && data.schedule) {{
                  const s = data.schedule;
                  const tbody = ensureSsuTbody();
                  if (tbody) {{
                    const tr = document.createElement("tr");
                    tr.setAttribute("data-ssu-row", String(s.id));

                    const tdId = document.createElement("td");
                    tdId.className = "mono";
                    tdId.textContent = "#" + s.id;
                    tr.appendChild(tdId);

                    const tdTitle = document.createElement("td");
                    const strong = document.createElement("strong");
                    strong.textContent = s.title || "Scheduled SSU";
                    tdTitle.appendChild(strong);
                    tr.appendChild(tdTitle);

                    const tdTime = document.createElement("td");
                    tdTime.className = "mono";
                    tdTime.textContent = window.vectorFormatLocalTime
                      ? window.vectorFormatLocalTime(s.scheduled_at || 0, "datetime")
                      : new Date((s.scheduled_at || 0) * 1000).toLocaleString(undefined, {{ year: "numeric", month: "short", day: "numeric", hour: "numeric", minute: "2-digit", timeZoneName: "short" }});
                    tr.appendChild(tdTime);

                    const tdTarget = document.createElement("td");
                    tdTarget.className = "muted";
                    const chLbl = s.channel_id && CFG.channelNames && CFG.channelNames[String(s.channel_id)]
                      ? "#" + CFG.channelNames[String(s.channel_id)]
                      : "Default channel";
                    const rLbl = s.role_id && CFG.roleNames && CFG.roleNames[String(s.role_id)]
                      ? "@" + CFG.roleNames[String(s.role_id)]
                      : "Default ping";
                    tdTarget.textContent = chLbl + " · " + rLbl;
                    tr.appendChild(tdTarget);

                    const tdOpts = document.createElement("td");
                    const recSpan = document.createElement("span");
                    recSpan.className = s.recurrence === "weekly" ? "pill pill-accent" : "pill";
                    recSpan.textContent = s.recurrence === "weekly" ? "Weekly" : "One-time";
                    tdOpts.appendChild(recSpan);
                    if (s.auto_ssv) {{
                      tdOpts.appendChild(document.createTextNode(" "));
                      const ssvSpan = document.createElement("span");
                      ssvSpan.className = "pill pill-open";
                      ssvSpan.textContent = "Auto-SSV";
                      tdOpts.appendChild(ssvSpan);
                    }}
                    tr.appendChild(tdOpts);

                    const tdAct = document.createElement("td");
                    const cBtn = document.createElement("button");
                    cBtn.type = "button";
                    cBtn.className = "btn btn-sm btn-danger";
                    cBtn.setAttribute("data-cancel-ssu", String(s.id));
                    cBtn.textContent = "Cancel";
                    bindCancelButton(cBtn);
                    tdAct.appendChild(cBtn);
                    tr.appendChild(tdAct);

                    tbody.appendChild(tr);
                    updateSsuCount();
                  }}
                  if (ssuBanner) {{
                    ssuBanner.className = "alert alert-ok";
                    ssuBanner.textContent = "Scheduled SSU #" + s.id + " (" + s.title + ").";
                  }}
                  ssuForm.reset();
                }} else if (ssuBanner) {{
                  ssuBanner.className = "alert";
                  ssuBanner.textContent = data.error || "Could not schedule SSU.";
                }}
              }} catch (_) {{
                if (ssuBanner) {{
                  ssuBanner.style.display = "block";
                  ssuBanner.className = "alert";
                  ssuBanner.textContent = "Network error while scheduling SSU.";
                }}
              }}
            }});
          }}
        }})();
        </script>
        """
        return web.Response(
            text=_layout_page(
                title=f"ER:LC Console — {guild.name}",
                body_html=body,
                session=session,
                is_owner=server._is_owner_session(session),
            ),
            content_type="text/html",
            headers={"X-Robots-Tag": "noindex, nofollow"},
        )

    async def handle_api_telemetry(request: web.Request) -> web.StreamResponse:
        _session, guild, _member, _config, err_resp = await _authorize_erlc_staff(
            request, is_api=True
        )
        if err_resp is not None:
            return err_resp
        assert guild is not None

        raw_range = request.query.get("range", "24h").strip().lower()
        if raw_range == "7d":
            hours = 168
            range_key = "7d"
        else:
            hours = 24
            range_key = "24h"

        store = get_erlc_intel_store(server.bot)
        points: list[dict[str, Any]] = await server.bot.db.run(
            store.get_telemetry_series, guild.id, hours
        )
        return web.json_response(
            {
                "ok": True,
                "guild_id": str(guild.id),
                "range": range_key,
                "hours": hours,
                "snapshots": points,
                "stats": summarize_telemetry_series(points),
            }
        )

    async def handle_api_history(request: web.Request) -> web.StreamResponse:
        _session, guild, _member, _config, err_resp = await _authorize_erlc_staff(
            request, is_api=True
        )
        if err_resp is not None:
            return err_resp
        assert guild is not None

        player = request.query.get("player", "").strip()
        if not player:
            return _json_err(400, "Query parameter 'player' is required.")
        try:
            days = max(1, min(int(request.query.get("days", "30")), 30))
        except ValueError:
            days = 30
        try:
            limit = max(1, min(int(request.query.get("limit", "50")), 100))
        except ValueError:
            limit = 50
        feed = request.query.get("feed", "").strip().lower() or None

        store = get_erlc_intel_store(server.bot)
        entries: list[LogHistoryEntry] = await server.bot.db.run(
            store.query_player_history,
            guild.id,
            player,
            days=days,
            limit=limit,
            feed=feed,
        )
        return web.json_response(
            {
                "ok": True,
                "guild_id": str(guild.id),
                "player": player,
                "days": days,
                "count": len(entries),
                "entries": [e.to_dict() for e in entries],
            }
        )

    async def handle_api_action(request: web.Request) -> web.StreamResponse:
        # Parse payload first so form-encoded csrf_token works alongside X-CSRF-Token header
        payload: dict[str, Any]
        ctype = (request.content_type or "").lower()
        if "json" in ctype:
            try:
                raw_json = await request.json()
            except ValueError:
                return _json_err(400, "Invalid JSON request body.")
            if not isinstance(raw_json, dict):
                return _json_err(400, "JSON body must be an object.")
            payload = raw_json
        else:
            form = await request.post()
            payload = {k: str(v) for k, v in form.items()}

        submitted_csrf = str(
            request.headers.get("X-CSRF-Token") or payload.get("csrf_token") or ""
        ).strip()

        session, guild, member, config, err_resp = await _authorize_erlc_staff(
            request, is_api=True, require_csrf=True, submitted_csrf=submitted_csrf
        )
        if err_resp is not None:
            return err_resp
        assert session is not None and guild is not None

        if config is None or not config.has_credentials():
            return _json_err(400, "ER:LC credentials are not configured for this server.")

        action = str(payload.get("action") or "")
        target = str(payload.get("target") or "")
        message = str(payload.get("message") or "")

        cmd, validation_err = sanitize_console_action(
            action, target=target, message=message
        )
        if validation_err or cmd is None:
            return _json_err(400, validation_err or "Invalid command parameters.")

        # Enforce 3-tier ER:LC RBAC if live member object is available
        if member is not None and not is_bot_owner(session.user_id, server.bot):
            allowed, denial_reason = can_run_erlc_command(
                member, config, cmd, bot=server.bot
            )
            if not allowed:
                return _json_err(
                    403, denial_reason or "You are not authorized to run this ER:LC action."
                )

        erlc_client = _get_erlc_client(server.bot)
        if erlc_client is None:
            return _json_err(503, "ER:LC API client is unavailable.")

        ok, erlc_err = await erlc_client.run_command(
            config.resolve_authorization(), config.server_key, cmd
        )

        # Record interactive audit log entry
        from erlc_bot.audit_log import record_audit_event

        await record_audit_event(
            server.bot,
            guild.id,
            category="erlc",
            action=f"erlc.console.{action}",
            actor_id=session.user_id,
            actor_name=session.global_name,
            source="web",
            target=target or None,
            summary=f"Web ER:LC console ran `{cmd}` ({'OK' if ok else f'Failed: {erlc_err}'})",
            details={"ok": ok, "error": erlc_err or None},
        )

        # Record audit log entry in SQLite (and Discord command log channel on success)
        db = getattr(server.bot, "db", None)
        if db is not None and hasattr(db, "add_license_audit"):
            await db.run(
                db.add_license_audit,
                actor=f"discord:{session.user_id} ({session.username})",
                action="dashboard_erlc_action",
                guild_id=guild.id,
                details={
                    "user_id": session.user_id,
                    "username": session.username,
                    "erlc_action": action.strip().lower(),
                    "target": target.strip() or None,
                    "command": cmd,
                    "ok": bool(ok),
                    "error": erlc_err if not ok else None,
                },
            )

        if ok:
            log_fn = getattr(server.bot, "_log_ingame_command", None)
            if callable(log_fn):
                actor_obj: Any = member or discord.Object(id=session.user_id)
                try:
                    await log_fn(guild, config, actor_obj, cmd)
                except Exception:
                    logger.debug("Could not mirror console action to Discord log channel", exc_info=True)
            return web.json_response(
                {
                    "ok": True,
                    "action": action.strip().lower(),
                    "command": cmd,
                    "message": f"Executed {cmd}",
                }
            )

        return web.json_response(
            {
                "ok": False,
                "action": action.strip().lower(),
                "command": cmd,
                "error": erlc_err or "ER:LC API rejected the command.",
            },
            status=502,
        )

    async def handle_api_create_schedule(request: web.Request) -> web.StreamResponse:
        payload: dict[str, Any]
        ctype = (request.content_type or "").lower()
        if "json" in ctype:
            try:
                raw_json = await request.json()
            except ValueError:
                return _json_err(400, "Invalid JSON request body.")
            if not isinstance(raw_json, dict):
                return _json_err(400, "JSON body must be an object.")
            payload = raw_json
        else:
            form = await request.post()
            payload = {k: str(v) for k, v in form.items()}

        submitted_csrf = str(
            request.headers.get("X-CSRF-Token") or payload.get("csrf_token") or ""
        ).strip()

        session, guild, _member, _config, err_resp = await _authorize_erlc_staff(
            request, is_api=True, require_csrf=True, submitted_csrf=submitted_csrf
        )
        if err_resp is not None:
            return err_resp
        assert session is not None and guild is not None

        raw_title = str(payload.get("title") or "")
        title = _clean_single_line(raw_title)[:120]
        if not title:
            return _json_err(400, "Session title is required.")

        raw_when = str(payload.get("when") or "").strip()
        try:
            scheduled_ts = parse_ssu_schedule_time(raw_when)
        except ValueError as exc:
            return _json_err(400, str(exc))

        recurrence = str(payload.get("recurrence") or "none").strip().lower()
        if recurrence not in VALID_RECURRENCES:
            return _json_err(400, "Recurrence must be 'none' or 'weekly'.")

        raw_auto_ssv = payload.get("auto_ssv", False)
        if isinstance(raw_auto_ssv, bool):
            auto_ssv = raw_auto_ssv
        else:
            auto_ssv = str(raw_auto_ssv).strip().lower() in {"1", "true", "on", "yes"}

        def _parse_opt_id(val: Any, label: str) -> tuple[int | None, str | None]:
            if val is None or val == "":
                return None, None
            if isinstance(val, int) and not isinstance(val, bool):
                return (val, None) if val > 0 else (None, f"{label} must be a valid selection.")
            s = str(val).strip()
            if not s:
                return None, None
            if s.isascii() and s.isdigit() and int(s) > 0:
                return int(s), None
            return None, f"{label} must be a valid selection."

        channel_id, ch_err = _parse_opt_id(payload.get("channel_id"), "Announcement Channel")
        if ch_err is not None:
            return _json_err(400, ch_err)
        role_id, role_err = _parse_opt_id(payload.get("role_id"), "Ping Role")
        if role_err is not None:
            return _json_err(400, role_err)

        host_label = session.global_name or session.username
        discord_event_id = await create_discord_scheduled_event_best_effort(
            guild,
            title=title[:100],
            scheduled_at=scheduled_ts,
            description=f"Scheduled ER:LC SSU hosted by {host_label}",
        )

        store = get_erlc_intel_store(server.bot)
        record: ScheduledSSU = await server.bot.db.run(
            store.create_scheduled_ssu,
            guild.id,
            title,
            session.user_id,
            scheduled_ts,
            recurrence=recurrence,
            channel_id=channel_id,
            role_id=role_id,
            discord_event_id=discord_event_id,
            auto_ssv=auto_ssv,
        )

        db = getattr(server.bot, "db", None)
        if db is not None and hasattr(db, "add_license_audit"):
            await db.run(
                db.add_license_audit,
                actor=f"discord:{session.user_id} ({session.username})",
                action="dashboard_ssu_schedule_create",
                guild_id=guild.id,
                details={
                    "schedule_id": record.id,
                    "title": record.title,
                    "recurrence": record.recurrence,
                    "channel_id": record.channel_id,
                    "role_id": record.role_id,
                    "auto_ssv": record.auto_ssv,
                },
            )

        return web.json_response(
            {"ok": True, "schedule": record.to_dict()},
            status=201,
        )

    async def handle_api_delete_schedule(request: web.Request) -> web.StreamResponse:
        submitted_csrf = str(request.headers.get("X-CSRF-Token") or "").strip()
        if not submitted_csrf and "json" in (request.content_type or "").lower():
            try:
                raw_json = await request.json()
                if isinstance(raw_json, dict):
                    submitted_csrf = str(raw_json.get("csrf_token") or "").strip()
            except ValueError:
                pass

        session, guild, _member, _config, err_resp = await _authorize_erlc_staff(
            request, is_api=True, require_csrf=True, submitted_csrf=submitted_csrf
        )
        if err_resp is not None:
            return err_resp
        assert session is not None and guild is not None

        try:
            schedule_id = int(request.match_info["schedule_id"])
            if schedule_id <= 0:
                raise ValueError
        except (KeyError, ValueError):
            return _json_err(400, "Invalid schedule ID.")

        store = get_erlc_intel_store(server.bot)
        cancelled: ScheduledSSU | None = await server.bot.db.run(
            store.cancel_scheduled_ssu, guild.id, schedule_id
        )
        if cancelled is None:
            return _json_err(404, f"Scheduled SSU #{schedule_id} was not found or is already cancelled.")

        if cancelled.discord_event_id:
            await delete_discord_scheduled_event_best_effort(
                guild, cancelled.discord_event_id
            )

        db = getattr(server.bot, "db", None)
        if db is not None and hasattr(db, "add_license_audit"):
            await db.run(
                db.add_license_audit,
                actor=f"discord:{session.user_id} ({session.username})",
                action="dashboard_ssu_schedule_cancel",
                guild_id=guild.id,
                details={
                    "schedule_id": cancelled.id,
                    "title": cancelled.title,
                },
            )

        return web.json_response(
            {"ok": True, "deleted": True, "schedule": cancelled.to_dict()}
        )

    app.router.add_get("/dashboard/{guild_id}/erlc", handle_erlc_console_page)
    app.router.add_get("/api/dashboard/{guild_id}/erlc/telemetry", handle_api_telemetry)
    app.router.add_get("/api/dashboard/{guild_id}/erlc/history", handle_api_history)
    app.router.add_post("/api/dashboard/{guild_id}/erlc/action", handle_api_action)
    app.router.add_post("/api/dashboard/{guild_id}/erlc/schedules", handle_api_create_schedule)
    app.router.add_delete(
        "/api/dashboard/{guild_id}/erlc/schedules/{schedule_id}",
        handle_api_delete_schedule,
    )
