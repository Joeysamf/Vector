"""Interactive Audit Log persistence, event recording, and filterable web viewer."""

from __future__ import annotations

import csv
import html
import io
import json
import logging
import sqlite3
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from aiohttp import web

from erlc_bot.utils import is_bot_owner

if TYPE_CHECKING:
    from erlc_bot.dashboard import TicketDashboardServer
    from erlc_bot.database import BotDatabase

logger = logging.getLogger(__name__)

VALID_AUDIT_CATEGORIES: tuple[str, ...] = (
    "erlc",
    "moderation",
    "appeals",
    "tickets",
    "applications",
    "settings",
    "staff",
    "public_page",
    "security",
)

AUDIT_CATEGORY_META: dict[str, tuple[str, str]] = {
    "erlc": ("🎮", "ER:LC"),
    "moderation": ("🛡️", "Moderation"),
    "appeals": ("⚖️", "Ban Appeals"),
    "tickets": ("🎫", "Tickets"),
    "applications": ("📝", "Applications"),
    "settings": ("⚙️", "Settings"),
    "staff": ("👥", "Staff Ops"),
    "public_page": ("🌐", "Public Page"),
    "security": ("🔒", "Security"),
}

AUDIT_PAGE_SIZE = 30


def init_audit_log_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            category TEXT NOT NULL,
            action TEXT NOT NULL,
            actor_id TEXT NOT NULL DEFAULT '',
            actor_name TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT 'discord',
            target TEXT NULL,
            summary TEXT NOT NULL,
            details_json TEXT NOT NULL DEFAULT '{}',
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_audit_logs_guild_created
            ON audit_logs(guild_id, created_at DESC, id DESC);
        CREATE INDEX IF NOT EXISTS idx_audit_logs_guild_cat
            ON audit_logs(guild_id, category, created_at DESC);
        """
    )
    conn.commit()


class AuditLogStore:
    """SQLite-backed audit log store."""

    def __init__(self, db: BotDatabase) -> None:
        self.db = db
        with self.db._lock:
            init_audit_log_tables(self.db._conn)

    def add_entry(
        self,
        *,
        guild_id: int,
        category: str,
        action: str,
        actor_id: int | str = "",
        actor_name: str = "",
        source: str = "discord",
        target: str | None = None,
        summary: str,
        details: dict[str, Any] | None = None,
        created_at: float | None = None,
    ) -> int:
        cat = category.strip().lower()
        if cat not in AUDIT_CATEGORY_META:
            cat = "settings"
        src = source.strip().lower()
        if src not in {"discord", "web", "system"}:
            src = "discord"
        ts = float(created_at) if created_at is not None else time.time()
        payload = json.dumps(details or {}, separators=(",", ":"), default=str)[:4000]
        with self.db._lock:
            cur = self.db._conn.execute(
                """
                INSERT INTO audit_logs (
                    guild_id, category, action, actor_id, actor_name,
                    source, target, summary, details_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(guild_id),
                    cat,
                    action.strip()[:80],
                    str(actor_id or "").strip()[:64],
                    (actor_name or "System").strip()[:120],
                    src,
                    (target.strip()[:160] if isinstance(target, str) and target.strip() else None),
                    summary.strip()[:500],
                    payload,
                    ts,
                ),
            )
            self.db._conn.commit()
            return int(cur.lastrowid or 0)

    def query_entries(
        self,
        guild_id: int,
        *,
        category: str = "",
        source: str = "",
        search: str = "",
        since_ts: float | None = None,
        limit: int = AUDIT_PAGE_SIZE,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        where: list[str] = ["guild_id = ?"]
        params: list[Any] = [int(guild_id)]

        clean_cat = category.strip().lower()
        if clean_cat and clean_cat != "all":
            where.append("category = ?")
            params.append(clean_cat)

        clean_src = source.strip().lower()
        if clean_src in {"discord", "web", "system"}:
            where.append("source = ?")
            params.append(clean_src)

        if since_ts is not None and since_ts > 0:
            where.append("created_at >= ?")
            params.append(float(since_ts))

        clean_q = search.strip()
        if clean_q:
            escaped = clean_q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            like = f"%{escaped}%"
            where.append(
                "(summary LIKE ? ESCAPE '\\' OR actor_name LIKE ? ESCAPE '\\' "
                "OR actor_id LIKE ? ESCAPE '\\' OR action LIKE ? ESCAPE '\\' "
                "OR COALESCE(target, '') LIKE ? ESCAPE '\\')"
            )
            params.extend([like, like, like, like, like])

        where_sql = " AND ".join(where)
        with self.db._lock:
            total_row = self.db._conn.execute(
                f"SELECT COUNT(*) AS cnt FROM audit_logs WHERE {where_sql}",
                params,
            ).fetchone()
            total = int(total_row["cnt"]) if total_row is not None else 0

            rows = self.db._conn.execute(
                f"""
                SELECT * FROM audit_logs
                WHERE {where_sql}
                ORDER BY created_at DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                [*params, max(1, min(int(limit), 200)), max(0, int(offset))],
            ).fetchall()

        items: list[dict[str, Any]] = []
        for row in rows:
            try:
                details = json.loads(row["details_json"] or "{}")
                if not isinstance(details, dict):
                    details = {}
            except json.JSONDecodeError:
                details = {}
            items.append(
                {
                    "id": int(row["id"]),
                    "guild_id": int(row["guild_id"]),
                    "category": str(row["category"]),
                    "action": str(row["action"]),
                    "actor_id": str(row["actor_id"]),
                    "actor_name": str(row["actor_name"]),
                    "source": str(row["source"]),
                    "target": row["target"],
                    "summary": str(row["summary"]),
                    "details": details,
                    "created_at": float(row["created_at"]),
                }
            )
        return items, total

    def prune_old(self, retention_days: int = 90) -> int:
        cutoff = time.time() - max(1, int(retention_days)) * 86400.0
        with self.db._lock:
            cur = self.db._conn.execute(
                "DELETE FROM audit_logs WHERE created_at < ?", (cutoff,)
            )
            self.db._conn.commit()
            return int(cur.rowcount)


_STORE_ATTR = "_audit_log_store"


def get_audit_log_store(bot_or_db: Any) -> AuditLogStore:
    db = getattr(bot_or_db, "db", bot_or_db)
    existing = getattr(db, _STORE_ATTR, None)
    if isinstance(existing, AuditLogStore):
        return existing
    store = AuditLogStore(db)
    setattr(db, _STORE_ATTR, store)
    return store


async def record_audit_event(
    bot: Any,
    guild_id: int | str,
    *,
    category: str,
    action: str,
    summary: str,
    actor_id: int | str = "",
    actor_name: str = "",
    source: str = "discord",
    target: str | None = None,
    details: dict[str, Any] | None = None,
) -> int:
    """Safely record an audit log entry without interrupting caller flows."""
    db = getattr(bot, "db", None)
    if db is None or not hasattr(db, "_conn"):
        return 0
    try:
        gid = int(guild_id)
        store = get_audit_log_store(db)
        return await db.run(
            store.add_entry,
            guild_id=gid,
            category=category,
            action=action,
            actor_id=actor_id,
            actor_name=actor_name,
            source=source,
            target=target,
            summary=summary,
            details=details,
        )
    except Exception:
        logger.debug("Could not record audit event %s for guild %s", action, guild_id, exc_info=True)
        return 0


def _window_to_since(window: str) -> float | None:
    now = time.time()
    cleaned = window.strip().lower()
    if cleaned == "24h":
        return now - 86400.0
    if cleaned == "7d":
        return now - 7 * 86400.0
    if cleaned == "30d":
        return now - 30 * 86400.0
    return None


def _fmt_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def register_audit_log_routes(
    dashboard: TicketDashboardServer,
    app: web.Application,
) -> None:
    """Register the interactive Audit Log Viewer routes on the dashboard app."""

    async def _require_staff(request: web.Request) -> tuple[Any, Any]:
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
        is_staff, _is_admin = await dashboard._resolve_guild_access(
            guild, session.user_id, oauth_guild
        )
        if not is_staff and not owner_override:
            raise web.HTTPForbidden(text="Staff access required to view the audit log.")
        return session, guild

    async def handle_audit_page(request: web.Request) -> web.StreamResponse:
        from erlc_bot.dashboard import _layout_page

        session, guild = await _require_staff(request)
        cat = request.query.get("category", "all").strip().lower() or "all"
        src = request.query.get("source", "all").strip().lower() or "all"
        window = request.query.get("window", "30d").strip().lower() or "30d"
        q = request.query.get("q", "").strip()
        try:
            page = max(1, int(request.query.get("page", "1")))
        except ValueError:
            page = 1

        store = get_audit_log_store(dashboard.bot)
        since_ts = _window_to_since(window)
        entries, total = await dashboard.bot.db.run(
            store.query_entries,
            guild.id,
            category=cat,
            source=src,
            search=q,
            since_ts=since_ts,
            limit=AUDIT_PAGE_SIZE,
            offset=(page - 1) * AUDIT_PAGE_SIZE,
        )
        total_pages = max(1, (total + AUDIT_PAGE_SIZE - 1) // AUDIT_PAGE_SIZE)

        def _url(**overrides: Any) -> str:
            params: dict[str, str] = {}
            vals = {
                "category": cat,
                "source": src,
                "window": window,
                "q": q,
                "page": str(page),
            }
            vals.update({k: str(v) for k, v in overrides.items()})
            for k, v in vals.items():
                if v and not (k == "category" and v == "all") and not (k == "source" and v == "all") and not (k == "page" and v == "1"):
                    params[k] = v
            qs = urlencode(params)
            return f"/dashboard/{guild.id}/audit" + (f"?{qs}" if qs else "")

        cat_pills = [
            f'<a class="filter-btn{" active" if cat == "all" else ""}" href="{html.escape(_url(category="all", page=1))}">All</a>'
        ]
        for key, (icon, label) in AUDIT_CATEGORY_META.items():
            cat_pills.append(
                f'<a class="filter-btn{" active" if cat == key else ""}" href="{html.escape(_url(category=key, page=1))}">{icon} {html.escape(label)}</a>'
            )

        rows_html: list[str] = []
        for entry in entries:
            icon, label = AUDIT_CATEGORY_META.get(entry["category"], ("📋", entry["category"].title()))
            src_badge = {
                "web": '<span class="pill pill-accent">Web</span>',
                "discord": '<span class="pill">Discord</span>',
                "system": '<span class="pill">System</span>',
            }.get(entry["source"], '<span class="pill">Other</span>')
            details_block = ""
            if entry["details"]:
                pretty = json.dumps(entry["details"], indent=2, default=str)
                details_block = (
                    f'<details style="margin-top:6px;"><summary class="muted" style="cursor:pointer;font-size:12px;">View metadata</summary>'
                    f'<pre style="margin:6px 0 0;padding:8px 10px;border-radius:8px;background:rgba(0,0,0,0.35);font-size:11px;overflow:auto;max-height:180px;">{html.escape(pretty)}</pre></details>'
                )
            target_html = (
                f'<code>{html.escape(str(entry["target"]))}</code>'
                if entry["target"]
                else '<span class="muted">—</span>'
            )
            rows_html.append(
                f"""
                <tr>
                  <td style="white-space:nowrap;">
                    <time data-ts="{int(entry['created_at'])}" data-fmt="datetime">{html.escape(_fmt_utc(entry['created_at']))}</time>
                  </td>
                  <td><span class="pill">{icon} {html.escape(label)}</span></td>
                  <td>
                    <div style="font-weight:600;">{html.escape(entry['actor_name'])}</div>
                    <div class="muted" style="font-size:11px;">{html.escape(entry['actor_id'])}</div>
                  </td>
                  <td>{src_badge}</td>
                  <td><code>{html.escape(entry['action'])}</code></td>
                  <td>{target_html}</td>
                  <td>
                    <div>{html.escape(entry['summary'])}</div>
                    {details_block}
                  </td>
                </tr>
                """
            )

        table_html = (
            f"""
            <div class="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Time</th>
                    <th>Category</th>
                    <th>Actor</th>
                    <th>Source</th>
                    <th>Action</th>
                    <th>Target</th>
                    <th>Summary</th>
                  </tr>
                </thead>
                <tbody>{"".join(rows_html)}</tbody>
              </table>
            </div>
            """
            if rows_html
            else '<div class="empty">No audit events match your current filters.</div>'
        )

        prev_btn = (
            f'<a class="btn btn-ghost btn-sm" href="{html.escape(_url(page=page - 1))}">← Prev</a>'
            if page > 1
            else '<span class="btn btn-ghost btn-sm" style="opacity:.4;pointer-events:none;">← Prev</span>'
        )
        next_btn = (
            f'<a class="btn btn-ghost btn-sm" href="{html.escape(_url(page=page + 1))}">Next →</a>'
            if page < total_pages
            else '<span class="btn btn-ghost btn-sm" style="opacity:.4;pointer-events:none;">Next →</span>'
        )

        export_qs = urlencode(
            {k: v for k, v in {"category": cat, "source": src, "window": window, "q": q, "format": "csv"}.items() if v}
        )

        body = f"""
        <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;margin-bottom:18px;">
          <div>
            <a class="meta-pill" href="/dashboard/{guild.id}">← Back to {html.escape(guild.name)}</a>
            <h1 style="margin:10px 0 4px;">Interactive Audit Log</h1>
            <p class="muted" style="margin:0;">Every Discord command, dashboard change, moderation case, ticket close, appeal, and application decision ({total} matching events).</p>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <a class="btn btn-ghost btn-sm" href="/api/dashboard/{guild.id}/audit?{html.escape(export_qs)}">⬇ Export CSV</a>
          </div>
        </div>

        <div class="card" style="margin-bottom:18px;">
          <form method="get" action="/dashboard/{guild.id}/audit" style="display:flex;flex-wrap:wrap;gap:10px;align-items:center;">
            <input type="hidden" name="category" value="{html.escape(cat)}">
            <input class="input" type="search" name="q" value="{html.escape(q)}" placeholder="Search actor, target, action, or summary..." style="flex:1;min-width:220px;">
            <select class="input" name="source" style="width:auto;">
              <option value="all"{" selected" if src == "all" else ""}>All Sources</option>
              <option value="discord"{" selected" if src == "discord" else ""}>Discord</option>
              <option value="web"{" selected" if src == "web" else ""}>Web Dashboard</option>
              <option value="system"{" selected" if src == "system" else ""}>System</option>
            </select>
            <select class="input" name="window" style="width:auto;">
              <option value="24h"{" selected" if window == "24h" else ""}>Last 24 hours</option>
              <option value="7d"{" selected" if window == "7d" else ""}>Last 7 days</option>
              <option value="30d"{" selected" if window == "30d" else ""}>Last 30 days</option>
              <option value="all"{" selected" if window == "all" else ""}>All time</option>
            </select>
            <button class="btn btn-primary btn-sm" type="submit">Filter</button>
          </form>
          <div class="filter-row" style="margin-top:12px;">
            {"".join(cat_pills)}
          </div>
        </div>

        {table_html}

        <div class="pagination" style="margin-top:14px;">
          {prev_btn}
          <span class="muted" style="font-size:13px;">Page {page} of {total_pages} ({total} events)</span>
          {next_btn}
        </div>
        """
        return web.Response(
            text=_layout_page(
                title=f"Audit Log — {guild.name}",
                body_html=body,
                session=session,
                is_owner=dashboard._is_owner_session(session),
            ),
            content_type="text/html",
        )

    async def handle_audit_api(request: web.Request) -> web.StreamResponse:
        _session, guild = await _require_staff(request)
        cat = request.query.get("category", "all").strip().lower() or "all"
        src = request.query.get("source", "all").strip().lower() or "all"
        window = request.query.get("window", "30d").strip().lower() or "30d"
        q = request.query.get("q", "").strip()
        fmt = request.query.get("format", "json").strip().lower()
        try:
            limit = max(1, min(200, int(request.query.get("limit", "100"))))
        except ValueError:
            limit = 100

        store = get_audit_log_store(dashboard.bot)
        entries, total = await dashboard.bot.db.run(
            store.query_entries,
            guild.id,
            category=cat,
            source=src,
            search=q,
            since_ts=_window_to_since(window),
            limit=limit,
            offset=0,
        )
        if fmt == "csv":
            buf = io.StringIO()
            writer = csv.writer(buf)
            writer.writerow(
                ["id", "timestamp_utc", "category", "action", "source", "actor_id", "actor_name", "target", "summary"]
            )
            for e in entries:
                writer.writerow(
                    [
                        e["id"],
                        _fmt_utc(e["created_at"]),
                        e["category"],
                        e["action"],
                        e["source"],
                        e["actor_id"],
                        e["actor_name"],
                        e["target"] or "",
                        e["summary"],
                    ]
                )
            return web.Response(
                text=buf.getvalue(),
                content_type="text/csv",
                headers={
                    "Content-Disposition": f'attachment; filename="vector-audit-{guild.id}.csv"',
                    "Cache-Control": "no-store",
                },
            )
        return web.json_response(
            {"ok": True, "total": total, "entries": entries},
            headers={"Cache-Control": "no-store"},
        )

    app.router.add_get("/dashboard/{guild_id}/audit", handle_audit_page)
    app.router.add_get("/api/dashboard/{guild_id}/audit", handle_audit_api)
