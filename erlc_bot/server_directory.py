"""Opt-In Public ER:LC Server Library (/servers) and Individual Server Pages (/s/{slug})."""

from __future__ import annotations

import hmac
import html
import logging
import re
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode

from aiohttp import web

from erlc_bot.audit_log import record_audit_event
from erlc_bot.config import GuildConfig
from erlc_bot.erlc_api import build_join_url
from erlc_bot.utils import is_bot_owner, safe_http_url

if TYPE_CHECKING:
    from erlc_bot.dashboard import TicketDashboardServer

logger = logging.getLogger(__name__)

DEFAULT_ERLC_MAX_PLAYERS = 60
_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9]+")
_SLUG_VALID_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,46}[a-z0-9])?$")
SUGGESTED_SERVER_TAGS: tuple[str, ...] = (
    "Strict RP",
    "Semi-Serious RP",
    "Daily SSUs",
    "Active Staff",
    "Whitelisted",
    "VC Optional",
    "VC Only",
    "Custom Liveries",
    "Hiring Staff",
)


def normalize_server_slug(raw: str, *, fallback_guild_id: int | None = None) -> str:
    """Convert *raw* into a clean URL slug, falling back to ``server-<id>``."""
    cleaned = _SLUG_CLEAN_RE.sub("-", (raw or "").strip().lower()).strip("-")
    cleaned = re.sub(r"-{2,}", "-", cleaned)[:48].strip("-")
    if len(cleaned) >= 3 and _SLUG_VALID_RE.fullmatch(cleaned):
        return cleaned
    if fallback_guild_id is not None:
        return f"server-{fallback_guild_id}"
    return "erlc-server"


def resolve_guild_slug(guild_id: int, guild_name: str, config: GuildConfig) -> str:
    if config.public_slug and _SLUG_VALID_RE.fullmatch(config.public_slug.strip().lower()):
        return config.public_slug.strip().lower()
    return normalize_server_slug(guild_name, fallback_guild_id=guild_id)


def _find_slug_conflict(
    config_store: Any,
    guild_id: int,
    candidate_slug: str,
    bot: Any,
) -> bool:
    cand = candidate_slug.strip().lower()
    for gid_str, cfg in list(getattr(config_store, "guilds", {}).items()):
        if not gid_str.isdigit() or int(gid_str) == int(guild_id):
            continue
        if not getattr(cfg, "public_directory_enabled", False):
            continue
        other_guild = bot.get_guild(int(gid_str))
        other_name = other_guild.name if other_guild is not None else f"server-{gid_str}"
        if resolve_guild_slug(int(gid_str), other_name, cfg) == cand:
            return True
    return False


def _pick_unique_slug(config_store: Any, guild_id: int, guild_name: str, bot: Any) -> str:
    base = normalize_server_slug(guild_name, fallback_guild_id=guild_id)
    if not _find_slug_conflict(config_store, guild_id, base, bot):
        return base
    fallback = f"{base[:36]}-{str(guild_id)[-6:]}"
    return normalize_server_slug(fallback, fallback_guild_id=guild_id)


def _latest_telemetry_snapshot(bot: Any, guild_id: int) -> dict[str, Any] | None:
    """Read the newest ER:LC telemetry point from SQLite (if fresh within 15 minutes)."""
    db = getattr(bot, "db", None)
    if db is None or not hasattr(db, "_conn"):
        return None
    try:
        with db._lock:
            row = db._conn.execute(
                """
                SELECT player_count, max_players, staff_count, queue_count, recorded_at
                FROM erlc_telemetry
                WHERE guild_id = ?
                ORDER BY recorded_at DESC
                LIMIT 1
                """,
                (int(guild_id),),
            ).fetchone()
    except Exception:
        return None
    if row is None:
        return None
    recorded_at = float(row["recorded_at"])
    is_fresh = (time.time() - recorded_at) <= 900.0
    return {
        "players": int(row["player_count"] or 0),
        "max_players": max(DEFAULT_ERLC_MAX_PLAYERS, int(row["max_players"] or DEFAULT_ERLC_MAX_PLAYERS)),
        "staff": int(row["staff_count"] or 0),
        "queue": int(row["queue_count"] or 0),
        "recorded_at": recorded_at,
        "fresh": is_fresh,
    }


def _list_open_application_forms(bot: Any, guild_id: int) -> list[dict[str, Any]]:
    db = getattr(bot, "db", None)
    if db is None or not hasattr(db, "_conn"):
        return []
    try:
        from erlc_bot.staff_apps import get_staff_ops_store

        store = get_staff_ops_store(db)
        forms = store.list_forms(guild_id)
        return [
            f
            for f in forms
            if bool(f.get("enabled", True)) and str(f.get("form_type") or "application") != "ban_appeal"
        ]
    except Exception:
        return []


def _list_upcoming_ssus(bot: Any, guild_id: int) -> list[dict[str, Any]]:
    db = getattr(bot, "db", None)
    if db is None or not hasattr(db, "_conn"):
        return []
    try:
        now = time.time()
        with db._lock:
            rows = db._conn.execute(
                """
                SELECT title, scheduled_for, recurrence
                FROM scheduled_ssus
                WHERE guild_id = ? AND status = 'scheduled' AND scheduled_for >= ?
                ORDER BY scheduled_for ASC
                LIMIT 3
                """,
                (int(guild_id), now - 300.0),
            ).fetchall()
        return [
            {
                "title": str(r["title"]),
                "scheduled_for": float(r["scheduled_for"]),
                "recurrence": str(r["recurrence"] or "none"),
            }
            for r in rows
        ]
    except Exception:
        return []


def collect_public_servers(bot: Any) -> list[dict[str, Any]]:
    """Build directory entries for every guild the bot is in that opted in."""
    entries: list[dict[str, Any]] = []
    config_store = getattr(bot, "config_store", None)
    if config_store is None:
        return entries

    for guild in list(getattr(bot, "guilds", [])):
        cfg = config_store.get(guild.id)
        if cfg is None or not cfg.public_directory_enabled:
            continue
        slug = resolve_guild_slug(guild.id, guild.name, cfg)
        telemetry = _latest_telemetry_snapshot(bot, guild.id)
        open_forms = _list_open_application_forms(bot, guild.id) if cfg.public_show_applications else []
        ssu_state = (cfg.session_state or "").strip().lower()
        players = telemetry["players"] if (telemetry and telemetry["fresh"]) else 0
        max_players = (
            max(DEFAULT_ERLC_MAX_PLAYERS, int(telemetry["max_players"]))
            if (telemetry and telemetry["fresh"])
            else DEFAULT_ERLC_MAX_PLAYERS
        )
        staff_online = telemetry["staff"] if (telemetry and telemetry["fresh"]) else 0
        queue_count = telemetry["queue"] if (telemetry and telemetry["fresh"]) else 0
        is_live = ssu_state in {"startup", "active", "ssu"} or players > 0
        join_code = (cfg.session_join_key or "").strip() if cfg.public_show_join_code else ""
        join_url = build_join_url(join_code) if join_code else ""
        banner_url = safe_http_url(
            cfg.session_banner_url or cfg.status_banner_url or ""
        )
        icon_url = str(guild.icon.url) if getattr(guild, "icon", None) is not None else ""
        invite_url = safe_http_url(cfg.public_invite_url or "") or ""
        entries.append(
            {
                "guild_id": guild.id,
                "name": cfg.server_name or cfg.session_server_name or guild.name,
                "discord_name": guild.name,
                "slug": slug,
                "tagline": cfg.public_tagline or "ER:LC private roleplay community powered by Vector.",
                "description": cfg.public_description or "",
                "invite_url": invite_url,
                "tags": list(cfg.public_tags or []),
                "icon_url": icon_url,
                "banner_url": banner_url or "",
                "member_count": int(getattr(guild, "member_count", 0) or 0),
                "players": players,
                "max_players": max_players,
                "staff": staff_online,
                "queue": queue_count,
                "telemetry_fresh": bool(telemetry and telemetry["fresh"]),
                "ssu_state": ssu_state,
                "is_live": is_live,
                "join_code": join_code,
                "join_url": join_url,
                "open_applications_count": len(open_forms),
                "open_applications": open_forms,
                "appeals_enabled": bool(cfg.ban_appeals_enabled and cfg.public_show_appeals),
                "schedule_text": cfg.schedule_text or "",
            }
        )
    return entries


def register_server_directory_routes(
    dashboard: TicketDashboardServer,
    app: web.Application,
) -> None:
    """Register `/servers`, `/servers/quick-list`, `/api/servers`, `/s/{slug}`, and `/dashboard/{guild_id}/public-page`."""

    async def _get_manageable_guilds(session: Any) -> list[dict[str, Any]]:
        if session is None:
            return []
        owner_override = is_bot_owner(session.user_id, dashboard.bot)
        oauth_by_id = {str(g.get("id")): g for g in (session.guilds or []) if g.get("id")}
        manageable: list[dict[str, Any]] = []
        for guild in sorted(dashboard.bot.guilds, key=lambda g: g.name.lower()):
            oauth_guild = oauth_by_id.get(str(guild.id))
            if oauth_guild is None and not owner_override:
                continue
            _is_staff, is_admin = await dashboard._resolve_guild_access(
                guild, session.user_id, oauth_guild
            )
            if not is_admin and not owner_override:
                continue
            cfg = dashboard.bot.config_store.get(guild.id) or GuildConfig()
            manageable.append(
                {
                    "guild_id": guild.id,
                    "name": cfg.server_name or cfg.session_server_name or guild.name,
                    "listed": bool(cfg.public_directory_enabled),
                    "slug": resolve_guild_slug(guild.id, guild.name, cfg),
                }
            )
        return manageable

    async def handle_servers_library(request: web.Request) -> web.StreamResponse:
        from erlc_bot.dashboard import _layout_page

        session = await dashboard._get_session_async(request)
        q = request.query.get("q", "").strip().lower()
        tag = request.query.get("tag", "").strip()
        sort = request.query.get("sort", "players").strip().lower() or "players"
        open_list_drawer = request.query.get("list") == "1"
        flash_msg = request.query.get("msg", "").strip()
        flash_err = request.query.get("err", "").strip()

        all_entries = await dashboard.bot.db.run(collect_public_servers, dashboard.bot)
        manageable_guilds = await _get_manageable_guilds(session)

        all_tags: list[str] = []
        for e in all_entries:
            for t in e["tags"]:
                if t not in all_tags:
                    all_tags.append(t)

        filtered = all_entries
        if q:
            filtered = [
                e
                for e in filtered
                if q in e["name"].lower()
                or q in e["tagline"].lower()
                or q in e["description"].lower()
                or any(q in t.lower() for t in e["tags"])
            ]
        if tag:
            tag_low = tag.lower()
            filtered = [e for e in filtered if any(t.lower() == tag_low for t in e["tags"])]

        if sort == "members":
            filtered.sort(key=lambda e: (-e["member_count"], -e["players"], e["name"].lower()))
        elif sort == "name":
            filtered.sort(key=lambda e: e["name"].lower())
        else:
            filtered.sort(key=lambda e: (-e["players"], -e["member_count"], e["name"].lower()))

        total_online = sum(e["players"] for e in all_entries)

        tag_pills = [
            f'<a class="filter-btn{" active" if not tag else ""}" href="/servers">All Tags</a>'
        ] + [
            f'<a class="filter-btn{" active" if tag.lower() == t.lower() else ""}" href="/servers?{urlencode({"tag": t, "sort": sort})}">{html.escape(t)}</a>'
            for t in all_tags[:16]
        ]

        # 1-Click "List Your Server" quick panel right on /servers
        if session is None:
            list_cta_btn = (
                f'<a class="btn btn-primary btn-sm" href="/auth/login?next={quote("/servers?list=1")}">＋ List Your Server</a>'
            )
            quick_list_panel = ""
        else:
            list_cta_btn = (
                '<button type="button" class="btn btn-primary btn-sm" onclick="const d=document.getElementById(\'quick-list-drawer\'); if(d){d.open=!d.open; d.scrollIntoView({behavior:\'smooth\',block:\'nearest\'});}">＋ List Your Server</button>'
            )
            unlisted = [g for g in manageable_guilds if not g["listed"]]
            listed_mine = [g for g in manageable_guilds if g["listed"]]

            if unlisted:
                opts = "".join(
                    f'<option value="{g["guild_id"]}">{html.escape(g["name"])}</option>'
                    for g in unlisted
                )
                quick_form = f"""
                <form method="post" action="/servers/quick-list" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:10px;align-items:end;margin-top:10px;">
                  <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
                  <div>
                    <label class="muted" style="font-size:12px;display:block;margin-bottom:4px;">Choose Your Server</label>
                    <select class="input" name="guild_id" required>{opts}</select>
                  </div>
                  <div>
                    <label class="muted" style="font-size:12px;display:block;margin-bottom:4px;">Discord Invite (optional)</label>
                    <input class="input" type="url" name="public_invite_url" placeholder="https://discord.gg/yourserver">
                  </div>
                  <div>
                    <label class="muted" style="font-size:12px;display:block;margin-bottom:4px;">Short Tagline (optional)</label>
                    <input class="input" type="text" name="public_tagline" maxlength="180" placeholder="Daily SSUs, active staff, realistic RP">
                  </div>
                  <div>
                    <button class="btn btn-primary btn-sm" type="submit" style="width:100%;">Publish to Library →</button>
                  </div>
                </form>
                """
            elif listed_mine:
                quick_form = '<p class="muted" style="margin:8px 0 0;font-size:13px;">All of your servers with Vector are already listed below!</p>'
            else:
                quick_form = (
                    '<p class="muted" style="margin:8px 0 0;font-size:13px;">'
                    'No servers with Admin access found yet. Invite Vector to your Discord server first, then come right back here to list it in one click.'
                    '</p>'
                )

            my_listed_html = ""
            if listed_mine:
                chips = "".join(
                    f"""
                    <span class="pill" style="display:inline-flex;align-items:center;gap:8px;padding:5px 10px;">
                      <strong>{html.escape(g['name'])}</strong>
                      <a href="/s/{html.escape(g['slug'])}" style="color:var(--accent);text-decoration:none;">View ↗</a>
                      <a href="/dashboard/{g['guild_id']}/public-page" style="color:var(--text-muted);text-decoration:none;">Edit</a>
                    </span>
                    """
                    for g in listed_mine
                )
                my_listed_html = f'<div style="margin-top:12px;display:flex;flex-wrap:wrap;gap:8px;align-items:center;"><span class="muted" style="font-size:12px;">Your listed servers:</span>{chips}</div>'

            quick_list_panel = f"""
            <details id="quick-list-drawer" class="card" style="margin-bottom:18px;"{' open' if open_list_drawer else ''}>
              <summary style="cursor:pointer;font-weight:700;font-size:15px;list-style:none;display:flex;align-items:center;justify-content:space-between;">
                <span>＋ Quick-List Your Server in 1 Click</span>
                <span class="muted" style="font-size:12px;font-weight:500;">Pick a server &amp; publish instantly</span>
              </summary>
              {quick_form}
              {my_listed_html}
            </details>
            """

        flash_html = (
            f'<div class="alert alert-ok">{html.escape(flash_msg)}</div>'
            if flash_msg
            else (f'<div class="alert">{html.escape(flash_err)}</div>' if flash_err else "")
        )

        cards_html: list[str] = []
        for e in filtered:
            banner = (
                f'<div style="height:110px;border-radius:12px 12px 0 0;background:url(\'{html.escape(e["banner_url"])}\') center/cover no-repeat;border-bottom:1px solid var(--border);margin:-18px -18px 14px;"></div>'
                if e["banner_url"]
                else ""
            )
            icon = (
                f'<img class="guild-img" src="{html.escape(e["icon_url"])}" alt="" style="width:46px;height:46px;border-radius:12px;">'
                if e["icon_url"]
                else f'<div class="guild-fallback" style="width:46px;height:46px;border-radius:12px;">{html.escape(e["name"][:2].upper())}</div>'
            )
            tags_row = "".join(
                f'<span class="pill" style="font-size:11px;">{html.escape(t)}</span>'
                for t in e["tags"][:4]
            )
            apps_badge = (
                f'<span class="pill pill-accent" style="font-size:11px;">📝 {e["open_applications_count"]} Open App{"s" if e["open_applications_count"] != 1 else ""}</span>'
                if e["open_applications_count"] > 0
                else ""
            )
            join_game_btn = (
                f'<a class="btn btn-primary btn-sm" href="{html.escape(e["join_url"])}" target="_blank" rel="noopener noreferrer">Join In-Game ↗</a>'
                if e["join_url"]
                else ""
            )
            discord_btn = (
                f'<a class="btn btn-ghost btn-sm" href="{html.escape(e["invite_url"])}" target="_blank" rel="noopener noreferrer">Discord ↗</a>'
                if e["invite_url"]
                else ""
            )
            meta_line = f"{e['member_count']:,} members"
            if e["telemetry_fresh"] and e["players"] > 0:
                meta_line += f" · {e['players']} / {e['max_players']} in-game"

            cards_html.append(
                f"""
                <article class="card card-clickable" style="display:flex;flex-direction:column;justify-content:space-between;overflow:hidden;">
                  <div>
                    {banner}
                    <div style="display:flex;align-items:center;gap:10px;min-width:0;margin-bottom:10px;">
                      {icon}
                      <div style="min-width:0;">
                        <h3 style="margin:0;font-size:17px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;">{html.escape(e['name'])}</h3>
                        <div class="muted" style="font-size:12px;">{meta_line}</div>
                      </div>
                    </div>
                    <p class="muted" style="font-size:13px;line-height:1.55;margin:0 0 12px;">{html.escape(e['tagline'][:180])}</p>
                    <div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:14px;">
                      {tags_row}
                      {apps_badge}
                    </div>
                  </div>
                  <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;padding-top:10px;border-top:1px solid var(--border);">
                    <a class="btn btn-accent btn-sm" href="/s/{html.escape(e['slug'])}">View Server Page →</a>
                    {join_game_btn}
                    {discord_btn}
                  </div>
                </article>
                """
            )

        empty_cta = (
            f'<a class="btn btn-primary btn-sm" href="/auth/login?next={quote("/servers?list=1")}">＋ List Your Server</a>'
            if session is None
            else '<button type="button" class="btn btn-primary btn-sm" onclick="const d=document.getElementById(\'quick-list-drawer\'); if(d){d.open=true; d.scrollIntoView({behavior:\'smooth\'});}">＋ List Your Server</button>'
        )
        grid_html = (
            f'<div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:16px;">{"".join(cards_html)}</div>'
            if cards_html
            else f"""
            <div class="card" style="text-align:center;padding:36px 24px;">
              <h3 style="margin:0 0 8px;">No Public Servers Listed Yet</h3>
              <p class="muted" style="max-width:460px;margin:0 auto 16px;">
                Own an ER:LC server with Vector? List it in one click right from this page.
              </p>
              {empty_cta}
            </div>
            """
        )

        body = f"""
        <section class="card" style="margin-bottom:18px;">
          <div style="display:flex;align-items:flex-end;justify-content:space-between;flex-wrap:wrap;gap:14px;">
            <div>
              <span class="pill pill-accent">Public ER:LC Server Library</span>
              <h1 style="margin:10px 0 6px;">Discover ER:LC Communities on Vector</h1>
              <p class="muted" style="margin:0;max-width:620px;line-height:1.6;">
                Browse Emergency Response: Liberty County communities powered by Vector — check player counts, open staff applications, and join in one click.
              </p>
            </div>
            <div style="display:flex;gap:10px;flex-wrap:wrap;align-items:center;">
              <div class="pill">🌐 <strong>{len(all_entries)}</strong> Listed</div>
              {f'<div class="pill pill-accent">👥 <strong>{total_online}</strong> In-Game</div>' if total_online > 0 else ''}
              {list_cta_btn}
            </div>
          </div>
          <form method="get" action="/servers" style="display:flex;flex-wrap:wrap;gap:10px;margin-top:16px;">
            <input class="input" type="search" name="q" value="{html.escape(q)}" placeholder="Search servers by name, description, or tag..." style="flex:1;min-width:220px;">
            {f'<input type="hidden" name="tag" value="{html.escape(tag)}">' if tag else ''}
            <select class="input" name="sort" style="width:auto;">
              <option value="players"{" selected" if sort in {"players", "live"} else ""}>Sort: Most Players</option>
              <option value="members"{" selected" if sort == "members" else ""}>Sort: Most Members</option>
              <option value="name"{" selected" if sort == "name" else ""}>Sort: A–Z</option>
            </select>
            <button class="btn btn-primary btn-sm" type="submit">Search</button>
          </form>
          {f'<div class="filter-row" style="margin-top:12px;">{"".join(tag_pills)}</div>' if len(tag_pills) > 1 else ''}
        </section>
        {flash_html}
        {quick_list_panel}
        {grid_html}
        """
        return web.Response(
            text=_layout_page(
                title="ER:LC Server Library — Vector",
                body_html=body,
                session=session,
                is_owner=dashboard._is_owner_session(session),
            ),
            content_type="text/html",
        )

    async def handle_quick_list_server(request: web.Request) -> web.StreamResponse:
        session = await dashboard._get_session_async(request)
        if session is None:
            raise web.HTTPFound(f"/auth/login?next={quote('/servers?list=1')}")
        form = await request.post()
        if not hmac.compare_digest(str(form.get("csrf_token") or ""), session.csrf_token):
            raise web.HTTPForbidden(text="Invalid CSRF token.")
        raw_gid = str(form.get("guild_id") or "").strip()
        if not raw_gid.isdigit():
            raise web.HTTPFound(f"/servers?list=1&err={quote('Please select a valid server.')}")
        gid = int(raw_gid)
        guild = dashboard.bot.get_guild(gid)
        if guild is None:
            raise web.HTTPFound(f"/servers?list=1&err={quote('Server not found.')}")

        owner_override = is_bot_owner(session.user_id, dashboard.bot)
        oauth_guild = next(
            (g for g in session.guilds if str(g.get("id")) == str(gid)), None
        )
        if oauth_guild is None and not owner_override:
            raise web.HTTPForbidden(text="You do not have access to this server.")
        _is_staff, is_admin = await dashboard._resolve_guild_access(
            guild, session.user_id, oauth_guild
        )
        if not is_admin and not owner_override:
            raise web.HTTPForbidden(text="Administrator access required to list this server.")

        raw_invite = str(form.get("public_invite_url") or "").strip()
        if raw_invite and not safe_http_url(raw_invite):
            raise web.HTTPFound(
                f"/servers?list=1&err={quote('Discord invite must be a valid http(s) URL.')}"
            )
        raw_tagline = str(form.get("public_tagline") or "").strip()[:180]

        config = dashboard.bot.config_store.get(gid) or GuildConfig()
        slug = (
            resolve_guild_slug(gid, guild.name, config)
            if config.public_slug
            else _pick_unique_slug(dashboard.bot.config_store, gid, guild.name, dashboard.bot)
        )
        if _find_slug_conflict(dashboard.bot.config_store, gid, slug, dashboard.bot):
            slug = _pick_unique_slug(dashboard.bot.config_store, gid, guild.name, dashboard.bot)

        config.public_directory_enabled = True
        config.public_slug = slug
        if raw_invite:
            config.public_invite_url = raw_invite
        if raw_tagline:
            config.public_tagline = raw_tagline

        dashboard.bot.config_store.guilds[str(gid)] = config
        await dashboard.bot.config_store.save_async(gid)
        await record_audit_event(
            dashboard.bot,
            gid,
            category="public_page",
            action="public_page.quick_list",
            actor_id=session.user_id,
            actor_name=session.global_name,
            source="web",
            target=f"/s/{slug}",
            summary=f"Quick-listed server in public Vector Server Library (/s/{slug})",
        )
        raise web.HTTPFound(f"/s/{slug}")

    async def handle_servers_api(request: web.Request) -> web.Response:
        entries = await dashboard.bot.db.run(collect_public_servers, dashboard.bot)
        safe_entries = [
            {
                "guild_id": str(e["guild_id"]),
                "name": e["name"],
                "slug": e["slug"],
                "url": f"/s/{e['slug']}",
                "tagline": e["tagline"],
                "tags": e["tags"],
                "member_count": e["member_count"],
                "players": e["players"],
                "max_players": e["max_players"],
                "invite_url": e["invite_url"],
                "join_code": e["join_code"],
                "open_applications_count": e["open_applications_count"],
                "appeals_enabled": e["appeals_enabled"],
            }
            for e in entries
        ]
        return web.json_response(
            {"ok": True, "count": len(safe_entries), "servers": safe_entries},
            headers={"Cache-Control": "public, max-age=30"},
        )

    async def handle_public_server_page(request: web.Request) -> web.StreamResponse:
        from erlc_bot.dashboard import _layout_page

        slug = request.match_info["slug"].strip().lower()
        session = await dashboard._get_session_async(request)
        entries = await dashboard.bot.db.run(collect_public_servers, dashboard.bot)
        entry = next(
            (e for e in entries if e["slug"] == slug or str(e["guild_id"]) == slug),
            None,
        )
        if entry is None:
            body = """
            <section class="card" style="max-width:560px;margin:40px auto;text-align:center;">
              <h1>Server Page Not Found</h1>
              <p class="muted">This ER:LC server either has not opted in to the public library or changed its page slug.</p>
              <a class="btn btn-primary btn-sm" href="/servers">Browse Server Library</a>
            </section>
            """
            return web.Response(
                status=404,
                text=_layout_page(
                    title="Server Not Found — Vector",
                    body_html=body,
                    session=session,
                    is_owner=dashboard._is_owner_session(session),
                ),
                content_type="text/html",
            )

        upcoming_ssus = await dashboard.bot.db.run(
            _list_upcoming_ssus, dashboard.bot, entry["guild_id"]
        )
        banner_html = (
            f'<div style="height:210px;border-radius:14px 14px 0 0;background:url(\'{html.escape(entry["banner_url"])}\') center/cover no-repeat;margin:-22px -22px 18px;border-bottom:1px solid var(--border);"></div>'
            if entry["banner_url"]
            else ""
        )
        icon_html = (
            f'<img class="guild-img" src="{html.escape(entry["icon_url"])}" alt="" style="width:68px;height:68px;border-radius:16px;">'
            if entry["icon_url"]
            else f'<div class="guild-fallback" style="width:68px;height:68px;border-radius:16px;font-size:22px;">{html.escape(entry["name"][:2].upper())}</div>'
        )
        tags_html = "".join(
            f'<a class="pill" href="/servers?{urlencode({"tag": t})}">{html.escape(t)}</a>'
            for t in entry["tags"]
        )
        actions: list[str] = []
        if entry["join_url"]:
            actions.append(
                f'<a class="btn btn-primary" href="{html.escape(entry["join_url"])}" target="_blank" rel="noopener noreferrer">🎮 Join In-Game ({html.escape(entry["join_code"])}) ↗</a>'
            )
        if entry["invite_url"]:
            actions.append(
                f'<a class="btn btn-accent" href="{html.escape(entry["invite_url"])}" target="_blank" rel="noopener noreferrer">Join Discord Server ↗</a>'
            )
        if entry["appeals_enabled"]:
            actions.append(
                f'<a class="btn btn-ghost" href="/appeal/{entry["guild_id"]}">⚖️ Ban Appeals</a>'
            )

        apps_section = ""
        if entry["open_applications"]:
            app_cards = "".join(
                f"""
                <div class="card" style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;">
                  <div>
                    <div style="font-weight:700;">{html.escape(str(f.get('name') or 'Application'))}</div>
                    <div class="muted" style="font-size:13px;">{html.escape(str(f.get('description') or 'Open for submissions')[:140])}</div>
                  </div>
                  <a class="btn btn-primary btn-sm" href="/apply/{entry['guild_id']}/{f['id']}">Apply Now →</a>
                </div>
                """
                for f in entry["open_applications"]
            )
            apps_section = f"""
            <div style="margin-top:20px;">
              <h2 style="margin:0 0 12px;">📝 Open Staff Applications</h2>
              <div style="display:flex;flex-direction:column;gap:10px;">{app_cards}</div>
            </div>
            """

        ssu_section = ""
        if upcoming_ssus or entry["schedule_text"]:
            ssu_items = "".join(
                f'<li><strong>{html.escape(s["title"])}</strong> — <time data-ts="{int(s["scheduled_for"])}" data-fmt="datetime"></time> ({html.escape(s["recurrence"])})</li>'
                for s in upcoming_ssus
            )
            sched_note = (
                f'<p class="muted" style="margin:0 0 8px;">{html.escape(entry["schedule_text"])}</p>'
                if entry["schedule_text"]
                else ""
            )
            ssu_section = f"""
            <div class="card" style="margin-top:18px;">
              <h3 style="margin:0 0 8px;">📅 SSU Schedule</h3>
              {sched_note}
              {f'<ul style="margin:0;padding-left:18px;line-height:1.7;">{ssu_items}</ul>' if ssu_items else ''}
            </div>
            """

        desc_section = (
            f"""
            <div class="card" style="margin-top:18px;">
              <h3 style="margin:0 0 8px;">About {html.escape(entry['name'])}</h3>
              <p style="margin:0;white-space:pre-wrap;line-height:1.65;">{html.escape(entry['description'])}</p>
            </div>
            """
            if entry["description"]
            else ""
        )

        body = f"""
        <div style="margin-bottom:14px;">
          <a class="meta-pill" href="/servers">← Back to Server Library</a>
        </div>
        <article class="card" style="padding:22px;overflow:hidden;">
          {banner_html}
          <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:16px;">
            <div style="display:flex;align-items:center;gap:14px;min-width:0;">
              {icon_html}
              <div style="min-width:0;">
                <h1 style="margin:0;">{html.escape(entry['name'])}</h1>
                <p class="muted" style="margin:6px 0 0;font-size:14px;">{html.escape(entry['tagline'])}</p>
              </div>
            </div>
            <div style="display:flex;flex-wrap:wrap;gap:8px;">
              {"".join(actions)}
            </div>
          </div>

          <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:10px;margin-top:18px;">
            <div class="stat-card">
              <div class="muted" style="font-size:12px;">In-Game Players</div>
              <div style="font-size:22px;font-weight:700;margin-top:4px;">{entry['players']} / {entry['max_players']}</div>
            </div>
            <div class="stat-card">
              <div class="muted" style="font-size:12px;">Online Staff</div>
              <div style="font-size:22px;font-weight:700;margin-top:4px;">{entry['staff']}</div>
            </div>
            <div class="stat-card">
              <div class="muted" style="font-size:12px;">Queue</div>
              <div style="font-size:22px;font-weight:700;margin-top:4px;">{entry['queue']}</div>
            </div>
            <div class="stat-card">
              <div class="muted" style="font-size:12px;">Discord Members</div>
              <div style="font-size:22px;font-weight:700;margin-top:4px;">{entry['member_count']:,}</div>
            </div>
          </div>

          {f'<div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:14px;">{tags_html}</div>' if tags_html else ''}
        </article>
        {desc_section}
        {ssu_section}
        {apps_section}
        """
        return web.Response(
            text=_layout_page(
                title=f"{entry['name']} — ER:LC Server Page",
                body_html=body,
                session=session,
                is_owner=dashboard._is_owner_session(session),
            ),
            content_type="text/html",
        )

    async def _require_admin(request: web.Request) -> tuple[Any, Any]:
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
            raise web.HTTPForbidden(text="No access to this server.")
        _is_staff, is_admin = await dashboard._resolve_guild_access(
            guild, session.user_id, oauth_guild
        )
        if not is_admin and not owner_override:
            raise web.HTTPForbidden(text="Administrator access required.")
        return session, guild

    async def handle_public_page_settings(request: web.Request) -> web.StreamResponse:
        from erlc_bot.dashboard import _layout_page

        session, guild = await _require_admin(request)
        config = dashboard.bot.config_store.get(guild.id) or GuildConfig()
        slug = resolve_guild_slug(guild.id, guild.name, config)
        public_url = f"{dashboard.base_url}/s/{slug}"
        flash = request.query.get("msg", "").strip()
        err = request.query.get("err", "").strip()
        flash_html = (
            f'<div class="alert alert-ok">{html.escape(flash)}</div>'
            if flash
            else (f'<div class="alert">{html.escape(err)}</div>' if err else "")
        )
        tags_csv = ", ".join(config.public_tags or [])
        suggested_html = " · ".join(SUGGESTED_SERVER_TAGS)

        body = f"""
        <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;margin-bottom:18px;">
          <div>
            <a class="meta-pill" href="/dashboard/{guild.id}">← Back to {html.escape(guild.name)}</a>
            <h1 style="margin:10px 0 4px;">🌐 Public Server Page &amp; Library Listing</h1>
            <p class="muted" style="margin:0;">List your server in the public Vector Server Library (<code>/servers</code>) with its own shareable page.</p>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <a class="btn btn-ghost btn-sm" href="/servers" target="_blank" rel="noopener noreferrer">Browse Library ↗</a>
            {f'<a class="btn btn-primary btn-sm" href="/s/{html.escape(slug)}" target="_blank" rel="noopener noreferrer">Open Public Page ↗</a>' if config.public_directory_enabled else ''}
          </div>
        </div>
        {flash_html}
        <form method="post" action="/dashboard/{guild.id}/public-page" class="card" style="display:flex;flex-direction:column;gap:14px;">
          <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
          <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;padding:12px 14px;border-radius:12px;background:rgba(255,255,255,0.03);border:1px solid var(--border);">
            <label style="display:flex;align-items:center;gap:10px;cursor:pointer;font-size:15px;">
              <input type="checkbox" name="public_directory_enabled" value="1"{" checked" if config.public_directory_enabled else ""}>
              <span><strong>Listed in Public Server Library</strong> <span class="muted" style="font-size:12px;">({html.escape(public_url)})</span></span>
            </label>
            <button class="btn btn-primary btn-sm" type="submit">Save Changes</button>
          </div>

          <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px;">
            <div>
              <label class="muted" style="font-size:12px;display:block;margin-bottom:4px;">Discord Invite URL (optional)</label>
              <input class="input" type="url" name="public_invite_url" value="{html.escape(config.public_invite_url or '')}" placeholder="https://discord.gg/yourserver">
            </div>
            <div>
              <label class="muted" style="font-size:12px;display:block;margin-bottom:4px;">Short Tagline (optional)</label>
              <input class="input" type="text" name="public_tagline" value="{html.escape(config.public_tagline or '')}" maxlength="180" placeholder="Serious ER:LC roleplay with daily SSUs and active staff.">
            </div>
          </div>

          <details style="border-top:1px solid var(--border);padding-top:12px;">
            <summary style="cursor:pointer;font-weight:600;font-size:13.5px;color:var(--text-secondary);">Optional Details (Custom URL Slug, Full Description, Tags &amp; Toggles)</summary>
            <div style="display:flex;flex-direction:column;gap:12px;margin-top:12px;">
              <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px;">
                <div>
                  <label class="muted" style="font-size:12px;display:block;margin-bottom:4px;">Custom Page Slug</label>
                  <input class="input" type="text" name="public_slug" value="{html.escape(slug)}" pattern="[a-z0-9-]{{3,48}}" maxlength="48" placeholder="liberty-county-rp">
                </div>
                <div>
                  <label class="muted" style="font-size:12px;display:block;margin-bottom:4px;">Tags (comma-separated, up to 6)</label>
                  <input class="input" type="text" name="public_tags" value="{html.escape(tags_csv)}" placeholder="Strict RP, Daily SSUs, Active Staff">
                  <div class="muted" style="font-size:11px;margin-top:4px;">Ideas: {html.escape(suggested_html)}</div>
                </div>
              </div>
              <div>
                <label class="muted" style="font-size:12px;display:block;margin-bottom:4px;">Full Server Description</label>
                <textarea class="input" name="public_description" rows="4" maxlength="2000" placeholder="Tell prospective players about your rules, departments, and community...">{html.escape(config.public_description or '')}</textarea>
              </div>
              <div style="display:flex;flex-wrap:wrap;gap:18px;">
                <label style="display:flex;align-items:center;gap:8px;cursor:pointer;">
                  <input type="checkbox" name="public_show_join_code" value="1"{" checked" if config.public_show_join_code else ""}>
                  <span>Show Join In-Game button &amp; join code</span>
                </label>
                <label style="display:flex;align-items:center;gap:8px;cursor:pointer;">
                  <input type="checkbox" name="public_show_applications" value="1"{" checked" if config.public_show_applications else ""}>
                  <span>Show open staff applications</span>
                </label>
                <label style="display:flex;align-items:center;gap:8px;cursor:pointer;">
                  <input type="checkbox" name="public_show_appeals" value="1"{" checked" if config.public_show_appeals else ""}>
                  <span>Show Ban Appeals button (if enabled)</span>
                </label>
              </div>
            </div>
          </details>
        </form>
        """
        return web.Response(
            text=_layout_page(
                title=f"Public Server Page — {guild.name}",
                body_html=body,
                session=session,
                is_owner=dashboard._is_owner_session(session),
            ),
            content_type="text/html",
        )

    async def handle_public_page_save(request: web.Request) -> web.StreamResponse:
        session, guild = await _require_admin(request)
        form = await request.post()
        if not hmac.compare_digest(str(form.get("csrf_token") or ""), session.csrf_token):
            raise web.HTTPForbidden(text="Invalid CSRF token.")
        config = dashboard.bot.config_store.get(guild.id) or GuildConfig()

        enabled = str(form.get("public_directory_enabled") or "") == "1"
        raw_slug = str(form.get("public_slug") or "").strip().lower()
        slug = normalize_server_slug(raw_slug or guild.name, fallback_guild_id=guild.id)
        if enabled and _find_slug_conflict(dashboard.bot.config_store, guild.id, slug, dashboard.bot):
            raise web.HTTPFound(
                f"/dashboard/{guild.id}/public-page?err={quote(f'The slug \"{slug}\" is already used by another listed server. Please choose a different slug.')}"
            )

        raw_invite = str(form.get("public_invite_url") or "").strip()
        if raw_invite and not safe_http_url(raw_invite):
            raise web.HTTPFound(
                f"/dashboard/{guild.id}/public-page?err={quote('Discord Invite URL must be a valid http(s) link.')}"
            )

        raw_tags = str(form.get("public_tags") or "")
        tags: list[str] = []
        for part in raw_tags.split(","):
            cleaned = part.strip()[:28]
            if cleaned and cleaned not in tags:
                tags.append(cleaned)
            if len(tags) >= 6:
                break

        config.public_directory_enabled = enabled
        config.public_slug = slug
        config.public_invite_url = raw_invite or None
        config.public_tagline = str(form.get("public_tagline") or "").strip()[:180] or None
        config.public_description = str(form.get("public_description") or "").strip()[:2000] or None
        config.public_tags = tags
        config.public_show_join_code = str(form.get("public_show_join_code") or "") == "1"
        config.public_show_applications = str(form.get("public_show_applications") or "") == "1"
        config.public_show_appeals = str(form.get("public_show_appeals") or "") == "1"

        dashboard.bot.config_store.guilds[str(guild.id)] = config
        await dashboard.bot.config_store.save_async(guild.id)
        await record_audit_event(
            dashboard.bot,
            guild.id,
            category="public_page",
            action="public_page.update",
            actor_id=session.user_id,
            actor_name=session.global_name,
            source="web",
            target=f"/s/{slug}",
            summary=f"Updated Public Server Page settings (listed={enabled}, slug={slug})",
        )
        raise web.HTTPFound(
            f"/dashboard/{guild.id}/public-page?msg={quote('Public Server Page settings saved!')}"
        )

    app.router.add_get("/servers", handle_servers_library)
    app.router.add_post("/servers/quick-list", handle_quick_list_server)
    app.router.add_get("/api/servers", handle_servers_api)
    app.router.add_get("/s/{slug}", handle_public_server_page)
    app.router.add_get("/dashboard/{guild_id}/public-page", handle_public_page_settings)
    app.router.add_post("/dashboard/{guild_id}/public-page", handle_public_page_save)
