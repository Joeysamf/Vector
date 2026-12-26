"""Owner-only License & Server Control Panel (/admin) and License API (/api/license/*)."""

from __future__ import annotations

import asyncio
import hmac
import html
import json
import logging
import secrets
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from aiohttp import web
import discord

from erlc_bot import __version__
from erlc_bot.cogs.erlc_commands import normalize_erlc_command
from erlc_bot.config import GuildConfig, VALID_ERLC_LOG_FEEDS
from erlc_bot.utils import is_valid_http_url
from erlc_bot.views import UpdateDmOptOutButton
from erlc_bot.licensing import (
    ALL_FEATURES,
    FEATURE_LABELS,
    INSTANCE_ONLINE_THRESHOLD_SECONDS,
    VALID_KEY_TYPES,
    compute_effective_features,
    is_key_expired,
    utc_day_ago,
)

if TYPE_CHECKING:
    from erlc_bot.dashboard import DashboardSession, TicketDashboardServer
    from erlc_bot.licensing import LicenseAuthority

logger = logging.getLogger(__name__)

NO_STORE_HEADERS = {"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"}


def _fmt_ts(ts: float | None) -> str:
    if ts is None:
        return "—"
    dt = datetime.fromtimestamp(float(ts), tz=timezone.utc)
    return dt.strftime("%Y-%m-%d %H:%M UTC")


def _fmt_ts_html(ts: float | None, *, empty: str = "—") -> str:
    if ts is None:
        return html.escape(empty)
    return f'<time data-ts="{int(float(ts))}" data-fmt="datetime">{html.escape(_fmt_ts(ts))}</time>'


def _fmt_ago(ts: float | None) -> str:
    if ts is None:
        return "Never"
    delta = max(0, int(time.time() - float(ts)))
    if delta < 60:
        return f"{delta}s ago"
    if delta < 3600:
        return f"{delta // 60}m ago"
    if delta < 86400:
        return f"{delta // 3600}h ago"
    return f"{delta // 86400}d ago"


def _fmt_duration(seconds: float) -> str:
    sec = max(0, int(seconds))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h >= 24:
        d, h = divmod(h, 24)
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m}m"
    return f"{m}m {s}s"


def _mask_secret(value: str) -> str:
    if not value:
        return "(not set)"
    if len(value) <= 6:
        return "•" * len(value)
    return f"{'•' * 12}{value[-4:]}"


def _parse_int_list_csv(raw: str) -> list[int]:
    result: list[int] = []
    for part in raw.replace("\n", ",").split(","):
        cleaned = part.strip()
        if cleaned.isdigit():
            val = int(cleaned)
            if val not in result:
                result.append(val)
    return result


def _parse_optional_int_field(raw: str) -> int | None:
    cleaned = raw.strip()
    return int(cleaned) if cleaned.isdigit() else None


def _status_badge(key_rec: dict[str, Any]) -> str:
    status = key_rec["status"]
    if status == "active" and is_key_expired(key_rec):
        status = "expired"
    colors = {
        "active": ("rgba(34,197,94,.16)", "#86efac", "ACTIVE"),
        "suspended": ("rgba(234,179,8,.18)", "#fde047", "SUSPENDED"),
        "revoked": ("rgba(239,68,68,.18)", "#fca5a5", "REVOKED"),
        "expired": ("rgba(156,163,175,.18)", "#d1d5db", "EXPIRED"),
    }
    bg, fg, label = colors.get(status, ("rgba(156,163,175,.18)", "#d1d5db", status.upper()))
    return (
        f'<span style="display:inline-block;padding:3px 9px;border-radius:999px;'
        f'font-size:11px;font-weight:700;background:{bg};color:{fg};">{label}</span>'
    )


class _SimpleRateLimiter:
    def __init__(self, max_requests: int, window_seconds: float) -> None:
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now = time.time()
        bucket = self._hits[key]
        cutoff = now - self.window_seconds
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= self.max_requests:
            return False
        bucket.append(now)
        return True


class OwnerAdminPanel:
    """Owner-only /admin web panel and /api/license/* HTTP control plane."""

    def __init__(self, dashboard: TicketDashboardServer) -> None:
        self.dashboard = dashboard
        self.bot = dashboard.bot
        self._validate_limiter = _SimpleRateLimiter(max_requests=20, window_seconds=60.0)
        self._heartbeat_limiter = _SimpleRateLimiter(max_requests=180, window_seconds=60.0)
        # One-time flash store for displaying newly created plaintext keys safely without query params
        # Maps flash_id -> (session_id, raw_key, label, expires_at)
        self._key_flashes: dict[str, tuple[str, str, str, float]] = {}

    @property
    def authority(self) -> LicenseAuthority:
        auth = self.bot.license.authority
        if auth is None:
            raise web.HTTPNotFound(text="License server is not enabled.")
        return auth

    def _remote_ip(self, request: web.Request) -> str:
        forwarded = request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
        if forwarded:
            return forwarded
        return str(request.remote or "unknown")

    async def _require_owner(self, request: web.Request) -> DashboardSession:
        session = await self.dashboard._get_session_async(request)
        if session is None:
            next_path = quote(request.rel_url.path_qs, safe="/?=&")
            raise web.HTTPFound(f"/auth/login?next={next_path}")
        if not self.bot.license.is_owner(session.user_id):
            from erlc_bot.dashboard import _layout_page

            body = """
            <div class="alert">
              <strong>403 Forbidden:</strong> The License &amp; Control Panel is restricted to the bot owner.
            </div>
            <a class="btn btn-ghost" href="/dashboard">← Back to Dashboard</a>
            """
            raise web.HTTPForbidden(
                text=_layout_page(
                    title="Owner Access Required",
                    body_html=body,
                    session=session,
                    is_owner=False,
                ),
                content_type="text/html",
                headers=NO_STORE_HEADERS,
            )
        return session

    def _verify_csrf(self, session: DashboardSession, submitted: str) -> None:
        if not submitted or not hmac.compare_digest(submitted, session.csrf_token):
            raise web.HTTPForbidden(text="Invalid CSRF token.", headers=NO_STORE_HEADERS)

    def _html_response(
        self,
        *,
        title: str,
        body_html: str,
        session: DashboardSession,
        status: int = 200,
    ) -> web.Response:
        from erlc_bot.dashboard import _layout_page

        return web.Response(
            status=status,
            text=_layout_page(
                title=title,
                body_html=body_html,
                session=session,
                is_owner=True,
            ),
            content_type="text/html",
            headers=NO_STORE_HEADERS,
        )

    def _store_key_flash(self, session_id: str, raw_key: str, label: str) -> str:
        now = time.time()
        for k in [fid for fid, (_, _, _, exp) in self._key_flashes.items() if exp < now]:
            self._key_flashes.pop(k, None)
        fid = secrets.token_urlsafe(12)
        self._key_flashes[fid] = (session_id, raw_key, label, now + 120.0)
        return fid

    def _consume_key_flash(
        self, session_id: str, flash_id: str | None
    ) -> tuple[str, str] | None:
        if not flash_id:
            return None
        entry = self._key_flashes.get(flash_id)
        if entry is None:
            return None
        owner_sid, raw_key, label, exp = entry
        if owner_sid != session_id or exp < time.time():
            return None
        self._key_flashes.pop(flash_id, None)
        return raw_key, label

    # ------------------------------------------------------------------
    # License Control Plane API (/api/license/*)
    # ------------------------------------------------------------------

    async def handle_api_validate(self, request: web.Request) -> web.Response:
        ip = self._remote_ip(request)
        if not self._validate_limiter.allow(ip):
            return web.json_response(
                {"valid": False, "status": "rate_limited", "reason": "Too many validation attempts."},
                status=429,
                headers=NO_STORE_HEADERS,
            )

        try:
            body = await request.json()
        except Exception:
            return web.json_response(
                {"valid": False, "status": "bad_request", "reason": "Invalid JSON body."},
                status=400,
                headers=NO_STORE_HEADERS,
            )
        if not isinstance(body, dict):
            return web.json_response(
                {"valid": False, "status": "bad_request", "reason": "JSON object expected."},
                status=400,
                headers=NO_STORE_HEADERS,
            )

        raw_key = str(body.get("license_key") or "")
        status_code, resp_data = await self.bot.db.run(
            self.authority.validate_self_hosted,
            raw_key,
            instance_id=str(body.get("instance_id") or ""),
            bot_user_id=(
                str(body["bot_user_id"]) if body.get("bot_user_id") is not None else None
            ),
            bot_username=str(body.get("bot_username") or ""),
            bot_version=str(body.get("bot_version") or ""),
            host_label=str(body.get("host_label") or ""),
            remote_ip=ip,
        )
        return web.json_response(resp_data, status=status_code, headers=NO_STORE_HEADERS)

    async def handle_api_heartbeat(self, request: web.Request) -> web.Response:
        ip = self._remote_ip(request)
        if not self._heartbeat_limiter.allow(ip):
            return web.json_response(
                {"valid": False, "status": "rate_limited", "reason": "Too many heartbeats."},
                status=429,
                headers=NO_STORE_HEADERS,
            )

        try:
            body = await request.json()
        except Exception:
            return web.json_response(
                {"valid": False, "status": "bad_request", "reason": "Invalid JSON body."},
                status=400,
                headers=NO_STORE_HEADERS,
            )
        if not isinstance(body, dict):
            return web.json_response(
                {"valid": False, "status": "bad_request", "reason": "JSON object expected."},
                status=400,
                headers=NO_STORE_HEADERS,
            )

        raw_key = str(body.get("license_key") or "")
        status_code, resp_data = await self.bot.db.run(
            self.authority.process_heartbeat,
            raw_key,
            body,
            remote_ip=ip,
        )
        return web.json_response(resp_data, status=status_code, headers=NO_STORE_HEADERS)

    # ------------------------------------------------------------------
    # Owner Web Panel (/admin)
    # ------------------------------------------------------------------

    async def _resolve_guild_owner_info(
        self, guild_id: str | int, *, allow_fetch: bool = False
    ) -> tuple[int | None, str | None]:
        gid_str = str(guild_id)
        if not gid_str.isdigit():
            return None, None
        live_guild = self.bot.get_guild(int(gid_str))
        if live_guild is None:
            return None, None
        owner = getattr(live_guild, "owner", None)
        owner_id = getattr(live_guild, "owner_id", None)
        if owner is not None:
            uid = getattr(owner, "id", None)
            if isinstance(uid, int):
                owner_id = uid
            uname = getattr(owner, "name", None) or getattr(owner, "global_name", None)
            if isinstance(uname, str) and uname.strip():
                return owner_id if isinstance(owner_id, int) else None, uname.strip()
        if isinstance(owner_id, int):
            cached = self.bot.get_user(owner_id)
            if cached is not None:
                uname = getattr(cached, "name", None) or getattr(cached, "global_name", None)
                if isinstance(uname, str) and uname.strip():
                    return owner_id, uname.strip()
            if allow_fetch:
                try:
                    fetched = await self.bot.fetch_user(owner_id)
                    uname = getattr(fetched, "name", None) or getattr(fetched, "global_name", None)
                    if isinstance(uname, str) and uname.strip():
                        return owner_id, uname.strip()
                except discord.HTTPException:
                    pass
            return owner_id, None
        return None, None

    @staticmethod
    def _render_owner_cell(owner_id: int | None, username: str | None) -> str:
        if owner_id is None:
            return '<span class="muted">—</span>'
        label = f"@{username}" if username else f"User {owner_id}"
        return (
            f'<div style="font-weight:600;">{html.escape(label)}</div>'
            f'<div class="muted" style="font-size:11px;font-family:monospace;">{owner_id}</div>'
        )

    @staticmethod
    def _render_owner_profile_button(
        owner_id: int | None, *, compact: bool = True
    ) -> str:
        if owner_id is None:
            return ""
        style = (
            "padding:5px 10px;font-size:12px;"
            if compact
            else "padding:8px 14px;font-size:13px;"
        )
        label = "👤 Profile ↗" if compact else "👤 Owner Profile ↗"
        return (
            f'<a class="btn btn-ghost" style="{style}" '
            f'href="https://discord.com/users/{owner_id}" '
            f'target="_blank" rel="noopener noreferrer">{label}</a>'
        )

    def _render_welcome_dm_button(
        self,
        guild_id: str | int,
        csrf_token: str,
        *,
        compact: bool = True,
    ) -> str:
        gid_str = str(guild_id)
        if not gid_str.isdigit() or self.bot.get_guild(int(gid_str)) is None:
            return ""
        style = (
            "padding:5px 10px;font-size:12px;"
            if compact
            else "padding:8px 14px;font-size:13px;"
        )
        label = "✉️ DM Owner" if compact else "✉️ Send Setup DM to Owner"
        return (
            f'<form method="post" action="/admin/servers/{html.escape(gid_str)}/welcome-dm" '
            f'style="display:inline;">'
            f'<input type="hidden" name="csrf_token" value="{html.escape(csrf_token)}">'
            f'<button class="btn btn-ghost" style="{style}" type="submit">{label}</button>'
            f"</form>"
        )

    def _admin_subnav(self, active: str) -> str:
        pending_drafts = self.bot.db.count_pending_update_drafts()
        updates_label = (
            f"📢 Broadcast Update ({pending_drafts})"
            if pending_drafts > 0
            else "📢 Broadcast Update"
        )

        def _btn(href: str, label: str, tab: str) -> str:
            cls = "btn btn-accent" if active == tab else "btn btn-ghost"
            return f'<a class="{cls}" href="{href}">{label}</a>'

        return f"""
        <div class="section-head" style="margin-top:0;">
          <div>
            <h2 style="font-size:24px;margin:0;">🔐 Owner License &amp; Control Panel</h2>
            <p class="muted" style="margin:4px 0 0;font-size:13px;">Private administration for hosted servers and self-hosted bot instances.</p>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            {_btn("/admin", "🔑 License Keys", "keys")}
            {_btn("/admin/servers", "🖥️ All Discord Servers", "servers")}
            {_btn("/admin/updates", updates_label, "updates")}
            {_btn("/admin/backups", "🗄️ DB Backups", "backups")}
          </div>
        </div>
        """

    async def handle_admin_home(self, request: web.Request) -> web.StreamResponse:
        session = await self._require_owner(request)
        auth = self.authority

        keys = await self.bot.db.run(self.bot.db.list_license_keys)
        guilds = await self.bot.db.run(self.bot.db.list_license_guilds)
        instances = await self.bot.db.run(self.bot.db.list_license_instances)
        usage_summary = await self.bot.db.run(auth.get_usage_summary)
        usage_7d_by_key = await self.bot.db.run(
            self.bot.db.get_license_usage_by_license, since_day_utc=utc_day_ago(6)
        )
        usage_all_by_key = await self.bot.db.run(self.bot.db.get_license_usage_by_license)

        now = time.time()
        online_instances = [
            i for i in instances if (now - i["last_heartbeat_at"]) <= INSTANCE_ONLINE_THRESHOLD_SECONDS
        ]
        active_keys = [k for k in keys if k["status"] == "active" and not is_key_expired(k, now)]
        guilds_by_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for g in guilds:
            guilds_by_key[g["license_id"]].append(g)
        online_by_key: dict[str, int] = defaultdict(int)
        for inst in online_instances:
            online_by_key[inst["license_id"]] += 1

        banners = ""
        if not auth.cipher.enabled:
            banners += (
                '<div class="alert"><strong>Warning:</strong> <code>CONFIG_ENCRYPTION_KEY</code> is not set. '
                "Set a Fernet key in <code>.env</code> to encrypt synced ER:LC credentials at rest.</div>"
            )

        flash_created = self._consume_key_flash(session.session_id, request.query.get("created"))
        if flash_created is not None:
            raw_key, label = flash_created
            esc_key = html.escape(raw_key)
            banners += f"""
            <div class="alert alert-ok" style="display:flex;flex-direction:column;gap:10px;">
              <div><strong>✅ Created license key for {html.escape(label)}</strong> — copy it now; it will not be shown in full again.</div>
              <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;">
                <code id="new-license-key" style="padding:8px 12px;background:rgba(5,5,7,0.85);border:1px solid var(--border);border-radius:8px;font-size:13px;word-break:break-all;">{esc_key}</code>
                <button class="btn btn-accent" type="button" onclick="navigator.clipboard.writeText(document.getElementById('new-license-key').textContent);this.textContent='Copied!';">Copy Key</button>
              </div>
            </div>
            """
        elif request.query.get("msg"):
            banners += f'<div class="alert alert-ok">{html.escape(request.query["msg"])}</div>'
        elif request.query.get("err"):
            banners += f'<div class="alert">{html.escape(request.query["err"])}</div>'

        feature_checkboxes = "".join(
            f'<label style="display:flex;align-items:center;gap:6px;font-size:13px;">'
            f'<input type="checkbox" name="features" value="{feat}" checked> {html.escape(FEATURE_LABELS[feat])}</label>'
            for feat in ALL_FEATURES
        )

        rows_html: list[str] = []
        for k in keys:
            kid = html.escape(k["id"])
            bound_count = len(guilds_by_key.get(k["id"], []))
            on_count = online_by_key.get(k["id"], 0)
            u7 = usage_7d_by_key.get(k["id"], 0)
            uall = usage_all_by_key.get(k["id"], 0)
            toggle_action = "active" if k["status"] == "suspended" else "suspended"
            toggle_label = "Resume" if k["status"] == "suspended" else "Suspend"
            suspend_btn = (
                ""
                if k["status"] == "revoked"
                else f"""
                <form method="post" action="/admin/keys/{kid}/status" style="display:inline;">
                  <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
                  <input type="hidden" name="status" value="{toggle_action}">
                  <button class="btn btn-ghost" style="padding:5px 10px;font-size:12px;" type="submit">{toggle_label}</button>
                </form>
                """
            )
            revoke_btn = (
                ""
                if k["status"] == "revoked"
                else f"""
                <form method="post" action="/admin/keys/{kid}/status" style="display:inline;" onsubmit="return confirm('Revoke key {html.escape(k['label'])}?');">
                  <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
                  <input type="hidden" name="status" value="revoked">
                  <button class="btn btn-ghost" style="padding:5px 10px;font-size:12px;color:#fca5a5;" type="submit">Revoke</button>
                </form>
                """
            )
            rows_html.append(
                f"""
                <tr>
                  <td>
                    <a href="/admin/keys/{kid}" style="font-weight:700;text-decoration:none;color:var(--accent);">{html.escape(k['label'])}</a>
                    <div class="muted" style="font-size:12px;font-family:monospace;">{html.escape(k['key_prefix'])}</div>
                  </td>
                  <td>{_status_badge(k)}</td>
                  <td style="font-size:13px;"><code>{html.escape(k['key_type'])}</code></td>
                  <td style="font-size:13px;">{bound_count} / {k['max_guilds']}</td>
                  <td style="font-size:13px;">{on_count} / {k['max_instances']}</td>
                  <td style="font-size:13px;">{u7} <span class="muted">/ {uall}</span></td>
                  <td style="font-size:12px;" class="muted">{html.escape(_fmt_ago(k['last_used_at']))}</td>
                  <td style="white-space:nowrap;">
                    <a class="btn btn-ghost" style="padding:5px 10px;font-size:12px;" href="/admin/keys/{kid}">Manage</a>
                    {suspend_btn}
                    {revoke_btn}
                  </td>
                </tr>
                """
            )

        table_body = (
            "".join(rows_html)
            if rows_html
            else '<tr><td colspan="8" class="muted" style="text-align:center;padding:24px;">No license keys created yet. Use the form above to generate your first key.</td></tr>'
        )

        body = f"""
        {self._admin_subnav("keys")}
        {banners}
        <div class="stats-grid">
          <div class="stat-card"><div class="stat-label">Active Keys</div><div class="stat-value">{len(active_keys)} / {len(keys)}</div></div>
          <div class="stat-card"><div class="stat-label">Licensed Servers</div><div class="stat-value">{len(guilds)}</div></div>
          <div class="stat-card"><div class="stat-label">Online Self-Hosted</div><div class="stat-value">{len(online_instances)}</div></div>
          <div class="stat-card"><div class="stat-label">Commands (Today / 7d / All)</div><div class="stat-value" style="font-size:17px;">{usage_summary['today']} / {usage_summary['last_7d']} / {usage_summary['all_time']}</div></div>
        </div>

        <div class="card" style="margin-bottom:24px;">
          <details open>
            <summary style="cursor:pointer;font-weight:700;font-size:16px;">➕ Create New License Key</summary>
            <form method="post" action="/admin/keys/create" style="margin-top:16px;display:flex;flex-direction:column;gap:14px;">
              <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
              <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px;">
                <label style="display:flex;flex-direction:column;gap:6px;font-size:13px;">
                  <span>Recipient / Label</span>
                  <input class="input" type="text" name="label" required placeholder="e.g. Liberty County RP" style="padding:9px 12px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
                </label>
                <label style="display:flex;flex-direction:column;gap:6px;font-size:13px;">
                  <span>Deployment Type</span>
                  <select name="key_type" style="padding:9px 12px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
                    <option value="both" selected>Both (Hosted + Self-Hosted)</option>
                    <option value="hosted">Hosted Bot Only (/activate)</option>
                    <option value="self_hosted">Self-Hosted Only (.env)</option>
                  </select>
                </label>
                <label style="display:flex;flex-direction:column;gap:6px;font-size:13px;">
                  <span>Max Discord Servers</span>
                  <input class="input" type="number" name="max_guilds" min="1" max="500" value="1" style="padding:9px 12px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
                </label>
                <label style="display:flex;flex-direction:column;gap:6px;font-size:13px;">
                  <span>Max Self-Hosted Instances</span>
                  <input class="input" type="number" name="max_instances" min="1" max="100" value="1" style="padding:9px 12px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
                </label>
                <label style="display:flex;flex-direction:column;gap:6px;font-size:13px;">
                  <span>Expires in Days (blank = never)</span>
                  <input class="input" type="number" name="expires_days" min="1" max="3650" placeholder="Never" style="padding:9px 12px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
                </label>
              </div>
              <label style="display:flex;flex-direction:column;gap:6px;font-size:13px;">
                <span>Notes (optional)</span>
                <input class="input" type="text" name="notes" placeholder="Discord user, payment ref, etc." style="padding:9px 12px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
              </label>
              <div>
                <div style="font-size:13px;font-weight:600;margin-bottom:8px;">Default Feature Access</div>
                <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:8px;">
                  {feature_checkboxes}
                </div>
              </div>
              <div>
                <button class="btn btn-accent" type="submit">Generate License Key</button>
              </div>
            </form>
          </details>
        </div>

        <div class="card" style="overflow-x:auto;">
          <h3 style="margin:0 0 8px;">Issued License Keys</h3>
          <table style="width:100%;border-collapse:collapse;font-size:14px;">
            <thead>
              <tr style="text-align:left;border-bottom:1px solid var(--border);color:var(--muted);font-size:12px;text-transform:uppercase;">
                <th style="padding:10px 8px;">Label / Key</th>
                <th style="padding:10px 8px;">Status</th>
                <th style="padding:10px 8px;">Type</th>
                <th style="padding:10px 8px;">Servers</th>
                <th style="padding:10px 8px;">Instances</th>
                <th style="padding:10px 8px;">Cmds (7d/All)</th>
                <th style="padding:10px 8px;">Last Used</th>
                <th style="padding:10px 8px;">Actions</th>
              </tr>
            </thead>
            <tbody>{table_body}</tbody>
          </table>
        </div>
        """
        return self._html_response(
            title="Owner Panel — License Keys", body_html=body, session=session
        )

    async def handle_create_key(self, request: web.Request) -> web.StreamResponse:
        session = await self._require_owner(request)
        form = await request.post()
        self._verify_csrf(session, str(form.get("csrf_token", "")).strip())

        label = str(form.get("label", "")).strip() or "Unnamed Key"
        notes = str(form.get("notes", "")).strip()
        key_type = str(form.get("key_type", "both")).strip()
        if key_type not in VALID_KEY_TYPES:
            key_type = "both"
        try:
            max_guilds = max(1, min(500, int(str(form.get("max_guilds", "1")).strip())))
        except ValueError:
            max_guilds = 1
        try:
            max_instances = max(1, min(100, int(str(form.get("max_instances", "1")).strip())))
        except ValueError:
            max_instances = 1

        expires_at: float | None = None
        raw_days = str(form.get("expires_days", "")).strip()
        if raw_days:
            try:
                days = int(raw_days)
                if days > 0:
                    expires_at = time.time() + days * 86400
            except ValueError:
                pass

        selected_features = set(form.getall("features", []))
        features = {f: (f in selected_features) for f in ALL_FEATURES}

        record, raw_key = await self.bot.db.run(
            self.authority.create_key,
            label=label,
            created_by=session.user_id,
            notes=notes,
            key_type=key_type,
            max_guilds=max_guilds,
            max_instances=max_instances,
            features=features,
            expires_at=expires_at,
        )
        flash_id = self._store_key_flash(session.session_id, raw_key, record["label"])
        raise web.HTTPFound(f"/admin?created={quote(flash_id)}", headers=NO_STORE_HEADERS)

    async def handle_key_detail(self, request: web.Request) -> web.StreamResponse:
        session = await self._require_owner(request)
        key_id = request.match_info["key_id"].strip()
        key_rec = await self.bot.db.run(self.bot.db.get_license_key_by_id, key_id)
        if key_rec is None:
            raise web.HTTPNotFound(text="License key not found.", headers=NO_STORE_HEADERS)

        guilds = await self.bot.db.run(self.bot.db.list_license_guilds, license_id=key_id)
        instances = await self.bot.db.run(self.bot.db.list_license_instances, license_id=key_id)
        usage = await self.bot.db.run(self.authority.get_usage_summary, license_id=key_id)
        usage_by_guild = await self.bot.db.run(
            self.bot.db.get_license_usage_by_guild, license_id=key_id
        )
        audit = await self.bot.db.run(
            self.bot.db.list_license_audit, license_id=key_id, limit=30
        )

        banner = ""
        if request.query.get("msg"):
            banner = f'<div class="alert alert-ok">{html.escape(request.query["msg"])}</div>'
        elif request.query.get("err"):
            banner = f'<div class="alert">{html.escape(request.query["err"])}</div>'

        key_features = compute_effective_features(key_rec["features"])
        feature_checks = "".join(
            f'<label style="display:flex;align-items:center;gap:6px;font-size:13px;">'
            f'<input type="checkbox" name="features" value="{feat}" {"checked" if key_features[feat] else ""}> '
            f'{html.escape(FEATURE_LABELS[feat])}</label>'
            for feat in ALL_FEATURES
        )

        type_opts = "".join(
            f'<option value="{t}" {"selected" if key_rec["key_type"] == t else ""}>{html.escape(t)}</option>'
            for t in VALID_KEY_TYPES
        )

        remaining_days = ""
        if key_rec["expires_at"] is not None:
            rem = max(0, int((key_rec["expires_at"] - time.time()) / 86400))
            remaining_days = str(rem)

        guild_rows = "".join(
            f"""
            <tr>
              <td><a href="/admin/servers/{html.escape(g['guild_id'])}" style="font-weight:700;color:var(--accent);text-decoration:none;">{html.escape(g['guild_name'] or g['guild_id'])}</a>
                <div class="muted" style="font-size:12px;font-family:monospace;">{html.escape(g['guild_id'])}</div>
              </td>
              <td><code>{html.escape(g['mode'])}</code></td>
              <td>{g['member_count']}</td>
              <td>{'<span style="color:#86efac;font-weight:700;">Active</span>' if g['enabled'] else '<span style="color:#fca5a5;font-weight:700;">Suspended</span>'}</td>
              <td>{usage_by_guild.get(g['guild_id'], 0)}</td>
              <td class="muted" style="font-size:12px;">{html.escape(_fmt_ago(g['last_seen_at']))}</td>
              <td style="white-space:nowrap;"><a class="btn btn-ghost" style="padding:5px 10px;font-size:12px;" href="/admin/servers/{html.escape(g['guild_id'])}">Inspect &amp; Controls</a> {self._render_welcome_dm_button(g['guild_id'], session.csrf_token)}</td>
            </tr>
            """
            for g in guilds
        ) or '<tr><td colspan="7" class="muted" style="padding:16px;text-align:center;">No servers bound to this key yet.</td></tr>'

        now = time.time()
        inst_rows = "".join(
            f"""
            <tr>
              <td><code>{html.escape(i['instance_id'][:12])}</code></td>
              <td>{html.escape(i['bot_username'] or '—')}</td>
              <td>{html.escape(i['bot_version'] or '—')}</td>
              <td>{html.escape(i['host_label'] or '—')}</td>
              <td><code>{html.escape(i['last_ip'] or '—')}</code></td>
              <td>{i['guild_count']}</td>
              <td>{html.escape(_fmt_duration(i['uptime_seconds']))}</td>
              <td>{'<span style="color:#86efac;font-weight:700;">● Online</span>' if (now - i['last_heartbeat_at']) <= INSTANCE_ONLINE_THRESHOLD_SECONDS else '<span class="muted">Offline</span>'} ({html.escape(_fmt_ago(i['last_heartbeat_at']))})</td>
            </tr>
            """
            for i in instances
        ) or '<tr><td colspan="8" class="muted" style="padding:16px;text-align:center;">No self-hosted instances have connected with this key.</td></tr>'

        cmd_rows = "".join(
            f'<tr><td><code>/{html.escape(c["command_name"])}</code></td><td>{c["count"]}</td></tr>'
            for c in usage["top_commands"]
        ) or '<tr><td colspan="2" class="muted" style="padding:12px;">No commands recorded yet.</td></tr>'

        audit_rows = "".join(
            f"""
            <tr>
              <td class="muted" style="font-size:12px;white-space:nowrap;">{_fmt_ts_html(a['timestamp'])}</td>
              <td><code>{html.escape(a['action'])}</code></td>
              <td style="font-size:12px;">{html.escape(a['actor'])}</td>
              <td style="font-size:12px;" class="muted">{html.escape(json.dumps(a['details']))}</td>
            </tr>
            """
            for a in audit
        ) or '<tr><td colspan="4" class="muted" style="padding:12px;">No audit events yet.</td></tr>'

        kid = html.escape(key_rec["id"])
        status_actions = []
        if key_rec["status"] == "active":
            status_actions.append(
                f'<form method="post" action="/admin/keys/{kid}/status" style="display:inline;">'
                f'<input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">'
                f'<input type="hidden" name="status" value="suspended">'
                f'<button class="btn btn-ghost" type="submit">⏸️ Suspend Key</button></form>'
            )
        elif key_rec["status"] == "suspended":
            status_actions.append(
                f'<form method="post" action="/admin/keys/{kid}/status" style="display:inline;">'
                f'<input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">'
                f'<input type="hidden" name="status" value="active">'
                f'<button class="btn btn-accent" type="submit">▶️ Reactivate Key</button></form>'
            )
        if key_rec["status"] != "revoked":
            status_actions.append(
                f'<form method="post" action="/admin/keys/{kid}/status" style="display:inline;" onsubmit="return confirm(\'Permanently revoke this key? Active bots and servers using it will lose access immediately.\');">'
                f'<input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">'
                f'<input type="hidden" name="status" value="revoked">'
                f'<button class="btn btn-ghost" style="color:#fca5a5;" type="submit">⛔ Revoke Key</button></form>'
            )
        status_actions.append(
            f'<form method="post" action="/admin/keys/{kid}/delete" style="display:inline;" onsubmit="return confirm(\'Delete this key permanently and unbind all its servers?\');">'
            f'<input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">'
            f'<button class="btn btn-ghost" style="color:#fca5a5;border-color:rgba(239,68,68,.4);" type="submit">🗑️ Delete Key</button></form>'
        )

        body = f"""
        {self._admin_subnav("keys")}
        <div style="margin-bottom:14px;"><a class="btn btn-ghost" href="/admin">← All Keys</a></div>
        {banner}
        <div class="card" style="margin-bottom:20px;">
          <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap;">
            <div>
              <h2 style="margin:0 0 6px;">{html.escape(key_rec['label'])} {_status_badge(key_rec)}</h2>
              <div class="muted" style="font-size:13px;">
                Prefix: <code>{html.escape(key_rec['key_prefix'])}</code> · Created: {_fmt_ts_html(key_rec['created_at'])}
                · Expires: {_fmt_ts_html(key_rec['expires_at'], empty='Never')}
                · Last Used: {html.escape(_fmt_ago(key_rec['last_used_at']))}
              </div>
            </div>
            <div style="display:flex;gap:8px;flex-wrap:wrap;">{"".join(status_actions)}</div>
          </div>
        </div>

        <div class="stats-grid">
          <div class="stat-card"><div class="stat-label">Servers Bound</div><div class="stat-value">{len(guilds)} / {key_rec['max_guilds']}</div></div>
          <div class="stat-card"><div class="stat-label">Commands Today</div><div class="stat-value">{usage['today']}</div></div>
          <div class="stat-card"><div class="stat-label">Commands (7d)</div><div class="stat-value">{usage['last_7d']}</div></div>
          <div class="stat-card"><div class="stat-label">Commands (All-Time)</div><div class="stat-value">{usage['all_time']}</div></div>
        </div>

        <div class="card" style="margin-bottom:20px;">
          <h3 style="margin:0 0 12px;">Key Settings &amp; Default Feature Access</h3>
          <form method="post" action="/admin/keys/{kid}/update" style="display:flex;flex-direction:column;gap:14px;">
            <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
            <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px;">
              <label style="display:flex;flex-direction:column;gap:6px;font-size:13px;">
                <span>Label</span>
                <input type="text" name="label" required value="{html.escape(key_rec['label'])}" style="padding:9px 12px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
              </label>
              <label style="display:flex;flex-direction:column;gap:6px;font-size:13px;">
                <span>Deployment Type</span>
                <select name="key_type" style="padding:9px 12px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">{type_opts}</select>
              </label>
              <label style="display:flex;flex-direction:column;gap:6px;font-size:13px;">
                <span>Max Servers</span>
                <input type="number" name="max_guilds" min="1" max="500" value="{key_rec['max_guilds']}" style="padding:9px 12px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
              </label>
              <label style="display:flex;flex-direction:column;gap:6px;font-size:13px;">
                <span>Max Instances</span>
                <input type="number" name="max_instances" min="1" max="100" value="{key_rec['max_instances']}" style="padding:9px 12px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
              </label>
              <label style="display:flex;flex-direction:column;gap:6px;font-size:13px;">
                <span>Set Expiration (days from now; blank = never)</span>
                <input type="number" name="expires_days" min="1" max="3650" value="{remaining_days}" placeholder="Never" style="padding:9px 12px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
              </label>
            </div>
            <label style="display:flex;flex-direction:column;gap:6px;font-size:13px;">
              <span>Notes</span>
              <input type="text" name="notes" value="{html.escape(key_rec['notes'])}" style="padding:9px 12px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
            </label>
            <div>
              <div style="font-size:13px;font-weight:600;margin-bottom:8px;">Default Feature Toggles (inherited by all servers on this key)</div>
              <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:8px;">{feature_checks}</div>
            </div>
            <div><button class="btn btn-accent" type="submit">Save Key Settings</button></div>
          </form>
        </div>

        <div class="card" style="margin-bottom:20px;overflow-x:auto;">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;">
            <h3 style="margin:0;">Bound Discord Servers</h3>
            <form method="post" action="/admin/keys/{kid}/bind-guild" style="display:flex;gap:8px;flex-wrap:wrap;">
              <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
              <input type="text" name="guild_id" required placeholder="Discord Server ID" style="padding:7px 10px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);font-size:13px;">
              <input type="text" name="guild_name" placeholder="Server Name (optional)" style="padding:7px 10px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);font-size:13px;">
              <button class="btn btn-ghost" type="submit" style="padding:7px 12px;font-size:13px;">+ Pre-Bind Server</button>
            </form>
          </div>
          <table style="width:100%;border-collapse:collapse;font-size:14px;margin-top:8px;">
            <thead>
              <tr style="text-align:left;border-bottom:1px solid var(--border);color:var(--muted);font-size:12px;text-transform:uppercase;">
                <th style="padding:8px;">Server</th><th style="padding:8px;">Mode</th><th style="padding:8px;">Members</th>
                <th style="padding:8px;">Access</th><th style="padding:8px;">Commands</th><th style="padding:8px;">Last Seen</th><th style="padding:8px;"></th>
              </tr>
            </thead>
            <tbody>{guild_rows}</tbody>
          </table>
        </div>

        <div class="card" style="margin-bottom:20px;overflow-x:auto;">
          <h3 style="margin:0 0 8px;">Self-Hosted Instances</h3>
          <table style="width:100%;border-collapse:collapse;font-size:13px;">
            <thead>
              <tr style="text-align:left;border-bottom:1px solid var(--border);color:var(--muted);font-size:12px;text-transform:uppercase;">
                <th style="padding:8px;">Instance</th><th style="padding:8px;">Bot User</th><th style="padding:8px;">Version</th>
                <th style="padding:8px;">Host</th><th style="padding:8px;">IP</th><th style="padding:8px;">Guilds</th>
                <th style="padding:8px;">Uptime</th><th style="padding:8px;">Status</th>
              </tr>
            </thead>
            <tbody>{inst_rows}</tbody>
          </table>
        </div>

        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:16px;">
          <div class="card">
            <h3 style="margin:0 0 8px;">Top Commands</h3>
            <table style="width:100%;border-collapse:collapse;font-size:13px;">
              <thead><tr style="text-align:left;border-bottom:1px solid var(--border);color:var(--muted);font-size:12px;"><th style="padding:6px;">Command</th><th style="padding:6px;">Runs</th></tr></thead>
              <tbody>{cmd_rows}</tbody>
            </table>
          </div>
          <div class="card" style="overflow-x:auto;">
            <h3 style="margin:0 0 8px;">Recent Audit Log</h3>
            <table style="width:100%;border-collapse:collapse;font-size:12px;">
              <thead><tr style="text-align:left;border-bottom:1px solid var(--border);color:var(--muted);"><th style="padding:6px;">Time</th><th style="padding:6px;">Action</th><th style="padding:6px;">Actor</th><th style="padding:6px;">Details</th></tr></thead>
              <tbody>{audit_rows}</tbody>
            </table>
          </div>
        </div>
        """
        return self._html_response(
            title=f"Key: {key_rec['label']} — Owner Panel",
            body_html=body,
            session=session,
        )

    async def handle_update_key(self, request: web.Request) -> web.StreamResponse:
        session = await self._require_owner(request)
        key_id = request.match_info["key_id"].strip()
        form = await request.post()
        self._verify_csrf(session, str(form.get("csrf_token", "")).strip())

        label = str(form.get("label", "")).strip() or "Unnamed Key"
        notes = str(form.get("notes", "")).strip()
        key_type = str(form.get("key_type", "both")).strip()
        try:
            max_guilds = max(1, min(500, int(str(form.get("max_guilds", "1")).strip())))
        except ValueError:
            max_guilds = 1
        try:
            max_instances = max(1, min(100, int(str(form.get("max_instances", "1")).strip())))
        except ValueError:
            max_instances = 1

        expires_at: float | None = None
        raw_days = str(form.get("expires_days", "")).strip()
        if raw_days:
            try:
                days = int(raw_days)
                if days > 0:
                    expires_at = time.time() + days * 86400
            except ValueError:
                pass

        selected_features = set(form.getall("features", []))
        features = {f: (f in selected_features) for f in ALL_FEATURES}

        updated = await self.bot.db.run(
            self.authority.update_key,
            key_id,
            actor=f"owner:{session.user_id}",
            label=label,
            notes=notes,
            key_type=key_type,
            max_guilds=max_guilds,
            max_instances=max_instances,
            features=features,
            expires_at=expires_at,
        )
        if updated is None:
            raise web.HTTPNotFound(text="License key not found.", headers=NO_STORE_HEADERS)
        raise web.HTTPFound(
            f"/admin/keys/{quote(key_id)}?msg={quote('Key settings saved.')}",
            headers=NO_STORE_HEADERS,
        )

    async def handle_key_status(self, request: web.Request) -> web.StreamResponse:
        session = await self._require_owner(request)
        key_id = request.match_info["key_id"].strip()
        form = await request.post()
        self._verify_csrf(session, str(form.get("csrf_token", "")).strip())

        status = str(form.get("status", "")).strip()
        if status not in ("active", "suspended", "revoked"):
            raise web.HTTPBadRequest(text="Invalid status.", headers=NO_STORE_HEADERS)

        updated = await self.bot.db.run(
            self.authority.set_key_status,
            key_id,
            status,
            actor=f"owner:{session.user_id}",
        )
        if updated is None:
            raise web.HTTPNotFound(text="License key not found.", headers=NO_STORE_HEADERS)
        referer = request.headers.get("Referer", "")
        key_label = updated["label"]
        dest = (
            f"/admin/keys/{quote(key_id)}?msg={quote(f'Key marked as {status}.')}"
            if f"/admin/keys/{key_id}" in referer
            else f"/admin?msg={quote(f'Key {key_label} marked as {status}.')}"
        )
        raise web.HTTPFound(dest, headers=NO_STORE_HEADERS)

    async def handle_delete_key(self, request: web.Request) -> web.StreamResponse:
        session = await self._require_owner(request)
        key_id = request.match_info["key_id"].strip()
        form = await request.post()
        self._verify_csrf(session, str(form.get("csrf_token", "")).strip())

        deleted = await self.bot.db.run(
            self.authority.delete_key, key_id, actor=f"owner:{session.user_id}"
        )
        if not deleted:
            raise web.HTTPNotFound(text="License key not found.", headers=NO_STORE_HEADERS)
        raise web.HTTPFound(
            f"/admin?msg={quote('License key deleted and unbound from all servers.')}",
            headers=NO_STORE_HEADERS,
        )

    async def handle_bind_guild(self, request: web.Request) -> web.StreamResponse:
        session = await self._require_owner(request)
        key_id = request.match_info["key_id"].strip()
        form = await request.post()
        self._verify_csrf(session, str(form.get("csrf_token", "")).strip())

        guild_id = str(form.get("guild_id", "")).strip()
        guild_name = str(form.get("guild_name", "")).strip()
        live_guild = self.bot.get_guild(int(guild_id)) if guild_id.isdigit() else None
        if live_guild is not None and not guild_name:
            guild_name = live_guild.name

        ok, msg = await self.bot.db.run(
            self.authority.bind_guild_by_license_id,
            key_id,
            guild_id=guild_id,
            guild_name=guild_name,
            member_count=int(getattr(live_guild, "member_count", 0) or 0) if live_guild else 0,
            mode="hosted",
            actor=f"owner:{session.user_id}",
        )
        if ok and live_guild is not None:
            cfg = self.bot.config_store.get(live_guild.id)
            await self.bot.db.run(
                self.authority.sync_hosted_guild_snapshot,
                live_guild.id,
                cfg,
                guild_name=live_guild.name,
                member_count=int(getattr(live_guild, "member_count", 0) or 0),
            )
        param = "msg" if ok else "err"
        raise web.HTTPFound(
            f"/admin/keys/{quote(key_id)}?{param}={quote(msg)}",
            headers=NO_STORE_HEADERS,
        )

    async def handle_servers_list(self, request: web.Request) -> web.StreamResponse:
        session = await self._require_owner(request)
        keys = {k["id"]: k for k in await self.bot.db.run(self.bot.db.list_license_keys)}
        licensed_guilds = await self.bot.db.run(self.bot.db.list_license_guilds)
        usage_all = await self.bot.db.run(self.bot.db.get_license_usage_by_guild)
        usage_7d = await self.bot.db.run(
            self.bot.db.get_license_usage_by_guild, since_day_utc=utc_day_ago(6)
        )

        # Merge licensed guilds + any live hosted guilds not yet bound to a key
        seen: set[str] = set()
        rows: list[str] = []

        for g in licensed_guilds:
            gid = g["guild_id"]
            seen.add(gid)
            owner_id, owner_username = await self._resolve_guild_owner_info(gid)
            key_rec = keys.get(g["license_id"])
            key_cell = (
                f'<a href="/admin/keys/{html.escape(key_rec["id"])}" style="color:var(--accent);text-decoration:none;font-weight:600;">{html.escape(key_rec["label"])}</a>'
                if key_rec
                else '<span class="muted">Unknown</span>'
            )
            eff = compute_effective_features(
                key_rec["features"] if key_rec else None, g["feature_overrides"]
            )
            enabled_feat_cnt = sum(1 for v in eff.values() if v)
            status_html = (
                '<span style="color:#86efac;font-weight:700;">Active</span>'
                if g["enabled"] and (key_rec and key_rec["status"] == "active" and not is_key_expired(key_rec))
                else '<span style="color:#fca5a5;font-weight:700;">Blocked</span>'
            )
            rows.append(
                f"""
                <tr>
                  <td>
                    <a href="/admin/servers/{html.escape(gid)}" style="font-weight:700;color:var(--accent);text-decoration:none;">{html.escape(g['guild_name'] or gid)}</a>
                    <div class="muted" style="font-size:12px;font-family:monospace;">{html.escape(gid)}</div>
                  </td>
                  <td>{self._render_owner_cell(owner_id, owner_username)}</td>
                  <td><code>{html.escape(g['mode'])}</code></td>
                  <td>{g['member_count']}</td>
                  <td>{key_cell}</td>
                  <td>{status_html}</td>
                  <td>{enabled_feat_cnt} / {len(ALL_FEATURES)}</td>
                  <td>{usage_7d.get(gid, 0)} <span class="muted">/ {usage_all.get(gid, 0)}</span></td>
                  <td class="muted" style="font-size:12px;">{html.escape(_fmt_ago(g['last_seen_at']))}</td>
                  <td style="white-space:nowrap;">
                    <a class="btn btn-ghost" style="padding:5px 10px;font-size:12px;" href="/admin/servers/{html.escape(gid)}">Manage</a>
                    {self._render_owner_profile_button(owner_id)}
                    {self._render_welcome_dm_button(gid, session.csrf_token)}
                  </td>
                </tr>
                """
            )

        for live_guild in list(self.bot.guilds):
            gid = str(live_guild.id)
            if gid in seen:
                continue
            owner_id, owner_username = await self._resolve_guild_owner_info(gid)
            is_exempt = live_guild.id in self.bot.license.exempt_guild_ids
            key_cell = (
                '<span style="color:#86efac;font-weight:600;">Owner Exempt</span>'
                if is_exempt
                else '<span style="color:#fde047;">Unactivated</span>'
            )
            rows.append(
                f"""
                <tr>
                  <td>
                    <a href="/admin/servers/{html.escape(gid)}" style="font-weight:700;color:var(--accent);text-decoration:none;">{html.escape(live_guild.name)}</a>
                    <div class="muted" style="font-size:12px;font-family:monospace;">{html.escape(gid)}</div>
                  </td>
                  <td>{self._render_owner_cell(owner_id, owner_username)}</td>
                  <td><code>hosted</code></td>
                  <td>{int(getattr(live_guild, 'member_count', 0) or 0)}</td>
                  <td>{key_cell}</td>
                  <td>{'<span style="color:#86efac;font-weight:700;">Exempt</span>' if is_exempt else '<span style="color:#fca5a5;">Awaiting /activate</span>'}</td>
                  <td>—</td>
                  <td>{usage_7d.get(gid, 0)} <span class="muted">/ {usage_all.get(gid, 0)}</span></td>
                  <td class="muted" style="font-size:12px;">Live</td>
                  <td style="white-space:nowrap;">
                    <a class="btn btn-ghost" style="padding:5px 10px;font-size:12px;" href="/admin/servers/{html.escape(gid)}">Inspect</a>
                    {self._render_owner_profile_button(owner_id)}
                    {self._render_welcome_dm_button(gid, session.csrf_token)}
                    <form method="post" action="/admin/servers/{html.escape(gid)}/leave" style="display:inline;" onsubmit="return confirm('Make the bot leave {html.escape(live_guild.name)}?');">
                      <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
                      <button class="btn btn-ghost" style="padding:5px 10px;font-size:12px;color:#fca5a5;border-color:rgba(239,68,68,.4);" type="submit">🚪 Leave</button>
                    </form>
                  </td>
                </tr>
                """
            )

        table_body = (
            "".join(rows)
            if rows
            else '<tr><td colspan="10" class="muted" style="padding:24px;text-align:center;">No Discord servers tracked yet.</td></tr>'
        )
        banner = ""
        if request.query.get("msg"):
            banner = f'<div class="alert alert-ok">{html.escape(request.query["msg"])}</div>'
        elif request.query.get("err"):
            banner = f'<div class="alert">{html.escape(request.query["err"])}</div>'

        body = f"""
        {self._admin_subnav("servers")}
        {banner}
        <div class="card" style="overflow-x:auto;">
          <h3 style="margin:0 0 10px;">All Tracked Discord Servers (Hosted &amp; Self-Hosted)</h3>
          <table style="width:100%;border-collapse:collapse;font-size:14px;">
            <thead>
              <tr style="text-align:left;border-bottom:1px solid var(--border);color:var(--muted);font-size:12px;text-transform:uppercase;">
                <th style="padding:10px 8px;">Server</th>
                <th style="padding:10px 8px;">Owner</th>
                <th style="padding:10px 8px;">Mode</th>
                <th style="padding:10px 8px;">Members</th>
                <th style="padding:10px 8px;">License Key</th>
                <th style="padding:10px 8px;">Status</th>
                <th style="padding:10px 8px;">Features</th>
                <th style="padding:10px 8px;">Cmds (7d/All)</th>
                <th style="padding:10px 8px;">Last Seen</th>
                <th style="padding:10px 8px;"></th>
              </tr>
            </thead>
            <tbody>{table_body}</tbody>
          </table>
        </div>
        """
        return self._html_response(
            title="All Servers — Owner Panel", body_html=body, session=session
        )

    async def handle_server_detail(self, request: web.Request) -> web.StreamResponse:
        session = await self._require_owner(request)
        guild_id = request.match_info["guild_id"].strip()
        if not guild_id.isdigit():
            raise web.HTTPNotFound(text="Invalid guild ID.", headers=NO_STORE_HEADERS)

        guild_rec = await self.bot.db.run(self.bot.db.get_license_guild, guild_id)
        key_rec = (
            await self.bot.db.run(self.bot.db.get_license_key_by_id, guild_rec["license_id"])
            if guild_rec is not None
            else None
        )
        live_guild = self.bot.get_guild(int(guild_id))
        if guild_rec is None and live_guild is None:
            raise web.HTTPNotFound(text="Server not found.", headers=NO_STORE_HEADERS)

        cfg_dict, snap_meta = await self.bot.db.run(
            self.authority.get_guild_config_snapshot, guild_id, bot=self.bot
        )
        cfg_obj = GuildConfig.from_dict(cfg_dict or {}, cipher=None)
        full_json = json.dumps(cfg_obj.to_dict(cipher=None), indent=2)

        usage = await self.bot.db.run(self.authority.get_usage_summary, guild_id=guild_id)
        audit = await self.bot.db.run(
            self.bot.db.list_license_audit, guild_id=guild_id, limit=25
        )

        guild_name = (
            (guild_rec["guild_name"] if guild_rec else "")
            or (live_guild.name if live_guild else guild_id)
        )
        mode = guild_rec["mode"] if guild_rec else "hosted"

        banner = ""
        if request.query.get("msg"):
            banner = f'<div class="alert alert-ok">{html.escape(request.query["msg"])}</div>'
        elif request.query.get("err"):
            banner = f'<div class="alert">{html.escape(request.query["err"])}</div>'

        sync_note = ""
        if snap_meta is not None and snap_meta.get("pending_override_ciphertext"):
            sync_note = (
                f'<div class="alert" style="border-color:rgba(234,179,8,.5);color:#fde047;">'
                f'⏳ Remote config override rev #{snap_meta["override_revision"]} is queued and will apply on the self-hosted bot\'s next heartbeat.'
                f"</div>"
            )

        # Per-guild access controls section (if bound to a key)
        access_section = ""
        if guild_rec is not None and key_rec is not None:
            key_feats = compute_effective_features(key_rec["features"])
            overrides = guild_rec["feature_overrides"]
            feat_rows: list[str] = []
            for feat in ALL_FEATURES:
                cur = overrides.get(feat)
                inherited_txt = "ON" if key_feats[feat] else "OFF"
                feat_rows.append(
                    f"""
                    <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;padding:8px 0;border-bottom:1px solid var(--border);">
                      <div>
                        <div style="font-weight:600;font-size:14px;">{html.escape(FEATURE_LABELS[feat])}</div>
                        <div class="muted" style="font-size:12px;">Key default: {inherited_txt}</div>
                      </div>
                      <select name="feat_{feat}" style="padding:7px 10px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);font-size:13px;">
                        <option value="inherit" {"selected" if cur is None else ""}>Inherit ({inherited_txt})</option>
                        <option value="on" {"selected" if cur is True else ""}>Force Enable</option>
                        <option value="off" {"selected" if cur is False else ""}>Force Disable</option>
                      </select>
                    </div>
                    """
                )

            access_section = f"""
            <div class="card" style="margin-bottom:20px;">
              <div style="display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;">
                <h3 style="margin:0;">🛡️ Server Access Controls</h3>
                <div style="display:flex;gap:8px;flex-wrap:wrap;">
                  <form method="post" action="/admin/servers/{html.escape(guild_id)}/unbind" onsubmit="return confirm('Unbind this server from its license key?');">
                    <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
                    <button class="btn btn-ghost" style="color:#fde047;font-size:13px;padding:7px 12px;" type="submit">Unbind Key</button>
                  </form>
                </div>
              </div>
              <form method="post" action="/admin/servers/{html.escape(guild_id)}/access" style="margin-top:12px;display:flex;flex-direction:column;gap:12px;">
                <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
                <label style="display:flex;align-items:center;gap:8px;font-weight:600;">
                  <input type="checkbox" name="enabled" value="1" {"checked" if guild_rec['enabled'] else ""}>
                  Server Access Active (uncheck to suspend this server immediately)
                </label>
                <div>{"".join(feat_rows)}</div>
                <div><button class="btn btn-accent" type="submit">Save Access Controls</button></div>
              </form>
            </div>
            """

        # Sensitive ER:LC credentials with click-to-reveal masking
        masked_srv = html.escape(_mask_secret(cfg_obj.server_key))
        masked_auth = html.escape(_mask_secret(cfg_obj.authorization))
        raw_srv_attr = html.escape(cfg_obj.server_key, quote=True)
        raw_auth_attr = html.escape(cfg_obj.authorization, quote=True)

        feed_checks = "".join(
            f'<label style="display:flex;align-items:center;gap:6px;font-size:13px;">'
            f'<input type="checkbox" name="erlc_log_feeds" value="{f}" {"checked" if f in cfg_obj.erlc_log_feeds else ""}> {f}</label>'
            for f in VALID_ERLC_LOG_FEEDS
        )

        cmd_rows = "".join(
            f'<tr><td><code>/{html.escape(c["command_name"])}</code></td><td>{c["count"]}</td></tr>'
            for c in usage["top_commands"]
        ) or '<tr><td colspan="2" class="muted" style="padding:10px;">No commands recorded yet.</td></tr>'

        audit_rows = "".join(
            f'<tr><td class="muted" style="font-size:12px;white-space:nowrap;">{_fmt_ts_html(a["timestamp"])}</td>'
            f'<td><code>{html.escape(a["action"])}</code></td>'
            f'<td style="font-size:12px;">{html.escape(a["actor"])}</td>'
            f'<td style="font-size:12px;" class="muted">{html.escape(json.dumps(a["details"]))}</td></tr>'
            for a in audit
        ) or '<tr><td colspan="4" class="muted" style="padding:10px;">No events yet.</td></tr>'

        key_link = (
            f'<a href="/admin/keys/{html.escape(key_rec["id"])}" style="color:var(--accent);">{html.escape(key_rec["label"])} ({html.escape(key_rec["key_prefix"])})</a>'
            if key_rec
            else ("Owner Exempt" if int(guild_id) in self.bot.license.exempt_guild_ids else "Not Activated")
        )

        if cfg_obj.has_credentials():
            remote_cmd_body = f"""
            <p class="muted" style="margin:0 0 10px;font-size:13px;">
              Execute any ER:LC private server command directly using this server's synced API credentials (prefix with <code>:</code> or enter bare, e.g. <code>:h Welcome!</code>, <code>:m Hello</code>, <code>:kick Player Reason</code>, <code>:weather clear</code>).
            </p>
            <form method="post" action="/admin/servers/{html.escape(guild_id)}/erlc-command" style="display:flex;gap:10px;flex-wrap:wrap;align-items:center;">
              <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
              <input type="text" name="command" required placeholder=":h Your in-game command..." style="flex:1;min-width:260px;padding:10px 12px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);font-family:monospace;font-size:14px;">
              <button class="btn btn-accent" type="submit">⚡ Send In-Game Command</button>
            </form>
            """
        else:
            remote_cmd_body = (
                '<p class="muted" style="margin:0;font-size:13px;">'
                "This server does not have ER:LC <code>server_key</code> and <code>authorization</code> configured yet. "
                "Add them in the GuildConfig editor below (or wait for the server to run <code>/setup</code>) to send remote in-game commands."
                "</p>"
            )

        owner_id, owner_username = await self._resolve_guild_owner_info(
            guild_id, allow_fetch=True
        )
        owner_meta = (
            f" · Owner: <strong>{html.escape('@' + owner_username if owner_username else f'User {owner_id}')}</strong> (<code>{owner_id}</code>)"
            if owner_id is not None
            else ""
        )

        body = f"""
        {self._admin_subnav("servers")}
        <div style="margin-bottom:14px;"><a class="btn btn-ghost" href="/admin/servers">← All Servers</a></div>
        {banner}
        {sync_note}
        <div class="card" style="margin-bottom:20px;">
          <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap;">
            <div>
              <h2 style="margin:0 0 6px;">{html.escape(guild_name)}</h2>
              <div class="muted" style="font-size:13px;">
                Guild ID: <code>{html.escape(guild_id)}</code>{owner_meta} · Mode: <code>{html.escape(mode)}</code>
                · License: {key_link}
                · Commands (Today / 7d / All): <strong>{usage['today']} / {usage['last_7d']} / {usage['all_time']}</strong>
              </div>
            </div>
            <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
              {self._render_owner_profile_button(owner_id, compact=False)}
              {self._render_welcome_dm_button(guild_id, session.csrf_token, compact=False)}
              <form method="post" action="/admin/servers/{html.escape(guild_id)}/leave" style="display:inline;" onsubmit="return confirm('Make the bot leave {html.escape(guild_name)}?');">
                <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
                <button class="btn btn-ghost" style="color:#fca5a5;border-color:rgba(239,68,68,.4);padding:8px 14px;font-size:13px;" type="submit">🚪 Force Leave Server</button>
              </form>
            </div>
          </div>
        </div>

        <div class="card" style="margin-bottom:20px;">
          <h3 style="margin:0 0 10px;">🎮 Remote In-Game ER:LC Command</h3>
          {remote_cmd_body}
        </div>

        {access_section}

        <div class="card" style="margin-bottom:20px;">
          <h3 style="margin:0 0 10px;">🔐 ER:LC API Credentials (Encrypted at Rest)</h3>
          <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:12px;">
            <div style="background:rgba(5,5,7,0.85);border:1px solid var(--border);border-radius:10px;padding:12px;">
              <div class="muted" style="font-size:12px;margin-bottom:6px;">Server-Key</div>
              <code id="cred-srv" data-masked="{masked_srv}" data-raw="{raw_srv_attr}" data-shown="0" style="word-break:break-all;">{masked_srv}</code>
              <div style="margin-top:8px;display:flex;gap:8px;">
                <button class="btn btn-ghost" style="padding:4px 10px;font-size:12px;" type="button" onclick="var e=document.getElementById('cred-srv');var s=e.dataset.shown==='1';e.textContent=s?e.dataset.masked:(e.dataset.raw||'(not set)');e.dataset.shown=s?'0':'1';this.textContent=s?'Reveal':'Hide';">Reveal</button>
                <button class="btn btn-ghost" style="padding:4px 10px;font-size:12px;" type="button" onclick="navigator.clipboard.writeText(document.getElementById('cred-srv').dataset.raw||'');this.textContent='Copied!';">Copy</button>
              </div>
            </div>
            <div style="background:rgba(5,5,7,0.85);border:1px solid var(--border);border-radius:10px;padding:12px;">
              <div class="muted" style="font-size:12px;margin-bottom:6px;">Authorization Token</div>
              <code id="cred-auth" data-masked="{masked_auth}" data-raw="{raw_auth_attr}" data-shown="0" style="word-break:break-all;">{masked_auth}</code>
              <div style="margin-top:8px;display:flex;gap:8px;">
                <button class="btn btn-ghost" style="padding:4px 10px;font-size:12px;" type="button" onclick="var e=document.getElementById('cred-auth');var s=e.dataset.shown==='1';e.textContent=s?e.dataset.masked:(e.dataset.raw||'(not set)');e.dataset.shown=s?'0':'1';this.textContent=s?'Reveal':'Hide';">Reveal</button>
                <button class="btn btn-ghost" style="padding:4px 10px;font-size:12px;" type="button" onclick="navigator.clipboard.writeText(document.getElementById('cred-auth').dataset.raw||'');this.textContent='Copied!';">Copy</button>
              </div>
            </div>
          </div>
        </div>

        <div class="card" style="margin-bottom:20px;">
          <h3 style="margin:0 0 12px;">⚙️ Full GuildConfig (guilds.json) Editor</h3>
          <form method="post" action="/admin/servers/{html.escape(guild_id)}/config" style="display:flex;flex-direction:column;gap:12px;">
            <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
            <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:10px;">
              <label style="display:flex;flex-direction:column;gap:4px;font-size:12px;"><span>Server Name</span>
                <input type="text" name="server_name" value="{html.escape(cfg_obj.server_name or '')}" style="padding:8px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
              </label>
              <label style="display:flex;flex-direction:column;gap:4px;font-size:12px;"><span>ER:LC Server-Key (leave blank to keep existing)</span>
                <input type="password" name="server_key" placeholder="Keep current" autocomplete="new-password" style="padding:8px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
              </label>
              <label style="display:flex;flex-direction:column;gap:4px;font-size:12px;"><span>ER:LC Authorization (leave blank to keep existing)</span>
                <input type="password" name="authorization" placeholder="Keep current" autocomplete="new-password" style="padding:8px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
              </label>
              <label style="display:flex;flex-direction:column;gap:4px;font-size:12px;"><span>Vote Threshold</span>
                <input type="number" name="vote_threshold" min="1" max="100" value="{cfg_obj.vote_threshold}" style="padding:8px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
              </label>
              <label style="display:flex;flex-direction:column;gap:4px;font-size:12px;"><span>Allowed Staff Role IDs (CSV)</span>
                <input type="text" name="allowed_role_ids" value="{','.join(str(x) for x in cfg_obj.allowed_role_ids)}" style="padding:8px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
              </label>
              <label style="display:flex;flex-direction:column;gap:4px;font-size:12px;"><span>Ping Role IDs (CSV)</span>
                <input type="text" name="ping_role_ids" value="{','.join(str(x) for x in cfg_obj.ping_role_ids)}" style="padding:8px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
              </label>
              <label style="display:flex;flex-direction:column;gap:4px;font-size:12px;"><span>DJ Role IDs (CSV)</span>
                <input type="text" name="dj_role_ids" value="{','.join(str(x) for x in cfg_obj.dj_role_ids)}" style="padding:8px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
              </label>
              <label style="display:flex;flex-direction:column;gap:4px;font-size:12px;"><span>Command Channel IDs (CSV)</span>
                <input type="text" name="command_channel_ids" value="{','.join(str(x) for x in cfg_obj.command_channel_ids)}" style="padding:8px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
              </label>
              <label style="display:flex;flex-direction:column;gap:4px;font-size:12px;"><span>Status Channel ID</span>
                <input type="text" name="status_channel_id" value="{cfg_obj.status_channel_id or ''}" style="padding:8px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
              </label>
              <label style="display:flex;flex-direction:column;gap:4px;font-size:12px;"><span>Log Channel ID</span>
                <input type="text" name="log_channel_id" value="{cfg_obj.log_channel_id or ''}" style="padding:8px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
              </label>
              <label style="display:flex;flex-direction:column;gap:4px;font-size:12px;"><span>ER:LC Feed Channel ID</span>
                <input type="text" name="erlc_log_channel_id" value="{cfg_obj.erlc_log_channel_id or ''}" style="padding:8px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
              </label>
              <label style="display:flex;flex-direction:column;gap:4px;font-size:12px;"><span>Staff Promotions Channel ID</span>
                <input type="text" name="staff_promotions_channel_id" value="{cfg_obj.staff_promotions_channel_id or ''}" style="padding:8px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
              </label>
              <label style="display:flex;flex-direction:column;gap:4px;font-size:12px;"><span>Staff Infractions &amp; Demotions Channel ID</span>
                <input type="text" name="staff_infractions_channel_id" value="{cfg_obj.staff_infractions_channel_id or ''}" style="padding:8px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
              </label>
              <label style="display:flex;flex-direction:column;gap:4px;font-size:12px;"><span>Feedback Channel ID</span>
                <input type="text" name="feedback_channel_id" value="{cfg_obj.feedback_channel_id or ''}" style="padding:8px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
              </label>
              <label style="display:flex;flex-direction:column;gap:4px;font-size:12px;"><span>Ticket Category ID</span>
                <input type="text" name="ticket_category_id" value="{cfg_obj.ticket_category_id or ''}" style="padding:8px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
              </label>
              <label style="display:flex;flex-direction:column;gap:4px;font-size:12px;"><span>Mod Scene Lobby VC ID</span>
                <input type="text" name="mod_scene_lobby_vc_id" value="{cfg_obj.mod_scene_lobby_vc_id or ''}" style="padding:8px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
              </label>
              <label style="display:flex;flex-direction:column;gap:4px;font-size:12px;"><span>Bot Nickname</span>
                <input type="text" name="bot_nickname" value="{html.escape(cfg_obj.bot_nickname or '')}" style="padding:8px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
              </label>
            </div>
            <div style="display:flex;gap:14px;flex-wrap:wrap;align-items:center;">
              <span style="font-size:12px;font-weight:600;">ER:LC Log Feeds:</span>
              {feed_checks}
            </div>
            <div><button class="btn btn-accent" type="submit">Save Structured Config</button></div>
          </form>

          <details style="margin-top:16px;border-top:1px solid var(--border);padding-top:14px;">
            <summary style="cursor:pointer;font-weight:700;font-size:14px;">📄 Full Raw guilds.json Editor (All Fields)</summary>
            <form method="post" action="/admin/servers/{html.escape(guild_id)}/config-json" style="margin-top:10px;display:flex;flex-direction:column;gap:10px;">
              <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
              <textarea name="config_json" rows="18" style="width:100%;font-family:monospace;font-size:12px;padding:12px;border-radius:10px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">{html.escape(full_json)}</textarea>
              <div><button class="btn btn-accent" type="submit">Save Raw JSON Config</button></div>
            </form>
          </details>
        </div>

        <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:16px;">
          <div class="card">
            <h3 style="margin:0 0 8px;">Server Top Commands</h3>
            <table style="width:100%;border-collapse:collapse;font-size:13px;">
              <thead><tr style="text-align:left;border-bottom:1px solid var(--border);color:var(--muted);font-size:12px;"><th style="padding:6px;">Command</th><th style="padding:6px;">Runs</th></tr></thead>
              <tbody>{cmd_rows}</tbody>
            </table>
          </div>
          <div class="card" style="overflow-x:auto;">
            <h3 style="margin:0 0 8px;">Server Audit Log</h3>
            <table style="width:100%;border-collapse:collapse;font-size:12px;">
              <thead><tr style="text-align:left;border-bottom:1px solid var(--border);color:var(--muted);"><th style="padding:6px;">Time</th><th style="padding:6px;">Action</th><th style="padding:6px;">Actor</th><th style="padding:6px;">Details</th></tr></thead>
              <tbody>{audit_rows}</tbody>
            </table>
          </div>
        </div>
        """
        return self._html_response(
            title=f"Server: {guild_name} — Owner Panel",
            body_html=body,
            session=session,
        )

    async def handle_server_access(self, request: web.Request) -> web.StreamResponse:
        session = await self._require_owner(request)
        guild_id = request.match_info["guild_id"].strip()
        form = await request.post()
        self._verify_csrf(session, str(form.get("csrf_token", "")).strip())

        enabled = form.get("enabled") == "1"
        overrides: dict[str, bool] = {}
        for feat in ALL_FEATURES:
            val = str(form.get(f"feat_{feat}", "inherit")).strip()
            if val == "on":
                overrides[feat] = True
            elif val == "off":
                overrides[feat] = False

        updated = await self.bot.db.run(
            self.authority.update_guild_access,
            guild_id,
            enabled=enabled,
            feature_overrides=overrides,
            actor=f"owner:{session.user_id}",
        )
        if updated is None:
            raise web.HTTPNotFound(text="Server not bound to a license.", headers=NO_STORE_HEADERS)
        raise web.HTTPFound(
            f"/admin/servers/{quote(guild_id)}?msg={quote('Server access controls updated.')}",
            headers=NO_STORE_HEADERS,
        )

    async def handle_server_config(self, request: web.Request) -> web.StreamResponse:
        session = await self._require_owner(request)
        guild_id = request.match_info["guild_id"].strip()
        form = await request.post()
        self._verify_csrf(session, str(form.get("csrf_token", "")).strip())

        existing_dict, _ = await self.bot.db.run(
            self.authority.get_guild_config_snapshot, guild_id, bot=self.bot
        )
        merged = dict(existing_dict or {})

        new_srv_key = str(form.get("server_key", "")).strip()
        if new_srv_key:
            merged["server_key"] = new_srv_key
        new_auth = str(form.get("authorization", "")).strip()
        if new_auth:
            merged["authorization"] = new_auth

        merged["server_name"] = str(form.get("server_name", "")).strip() or None
        merged["bot_nickname"] = str(form.get("bot_nickname", "")).strip() or None
        try:
            vt = int(str(form.get("vote_threshold", "15")).strip())
            merged["vote_threshold"] = max(1, min(100, vt))
        except ValueError:
            pass

        merged["allowed_role_ids"] = _parse_int_list_csv(str(form.get("allowed_role_ids", "")))
        merged["ping_role_ids"] = _parse_int_list_csv(str(form.get("ping_role_ids", "")))
        merged["dj_role_ids"] = _parse_int_list_csv(str(form.get("dj_role_ids", "")))
        merged["command_channel_ids"] = _parse_int_list_csv(
            str(form.get("command_channel_ids", ""))
        )
        for field_name in (
            "status_channel_id",
            "log_channel_id",
            "erlc_log_channel_id",
            "staff_promotions_channel_id",
            "staff_infractions_channel_id",
            "feedback_channel_id",
            "ticket_category_id",
            "mod_scene_lobby_vc_id",
        ):
            merged[field_name] = _parse_optional_int_field(str(form.get(field_name, "")))

        merged["erlc_log_feeds"] = [
            f for f in form.getall("erlc_log_feeds", []) if f in VALID_ERLC_LOG_FEEDS
        ]

        ok, msg = await self.bot.db.run(
            self.authority.save_guild_config_from_admin,
            guild_id,
            merged,
            actor=f"owner:{session.user_id}",
            bot=self.bot,
        )
        if ok and guild_id.isdigit():
            live_cfg = self.bot.config_store.get(int(guild_id))
            if live_cfg is not None:
                try:
                    await self.bot.refresh_guild_embeds(int(guild_id), live_cfg)
                except Exception:
                    logger.debug("Could not refresh embeds after /admin config edit", exc_info=True)
        param = "msg" if ok else "err"
        raise web.HTTPFound(
            f"/admin/servers/{quote(guild_id)}?{param}={quote(msg)}",
            headers=NO_STORE_HEADERS,
        )

    async def handle_server_config_json(self, request: web.Request) -> web.StreamResponse:
        session = await self._require_owner(request)
        guild_id = request.match_info["guild_id"].strip()
        form = await request.post()
        self._verify_csrf(session, str(form.get("csrf_token", "")).strip())

        raw_json = str(form.get("config_json", "")).strip()
        try:
            parsed = json.loads(raw_json)
            if not isinstance(parsed, dict):
                raise ValueError("JSON root must be an object.")
        except Exception as exc:
            raise web.HTTPFound(
                f"/admin/servers/{quote(guild_id)}?err={quote(f'Invalid JSON: {exc}')}",
                headers=NO_STORE_HEADERS,
            )

        ok, msg = await self.bot.db.run(
            self.authority.save_guild_config_from_admin,
            guild_id,
            parsed,
            actor=f"owner:{session.user_id}",
            bot=self.bot,
        )
        if ok and guild_id.isdigit():
            live_cfg = self.bot.config_store.get(int(guild_id))
            if live_cfg is not None:
                try:
                    await self.bot.refresh_guild_embeds(int(guild_id), live_cfg)
                except Exception:
                    logger.debug("Could not refresh embeds after /admin JSON edit", exc_info=True)
        param = "msg" if ok else "err"
        raise web.HTTPFound(
            f"/admin/servers/{quote(guild_id)}?{param}={quote(msg)}",
            headers=NO_STORE_HEADERS,
        )

    async def handle_server_erlc_command(self, request: web.Request) -> web.StreamResponse:
        session = await self._require_owner(request)
        guild_id = request.match_info["guild_id"].strip()
        if not guild_id.isdigit():
            raise web.HTTPNotFound(text="Invalid guild ID.", headers=NO_STORE_HEADERS)

        form = await request.post()
        self._verify_csrf(session, str(form.get("csrf_token", "")).strip())

        raw_command = str(form.get("command", "")).strip()
        normalized = normalize_erlc_command(raw_command)
        if normalized is None:
            raise web.HTTPFound(
                f"/admin/servers/{quote(guild_id)}?err={quote('Enter a valid ER:LC command (e.g. :h Hello).')}",
                headers=NO_STORE_HEADERS,
            )

        cfg_dict, _ = await self.bot.db.run(
            self.authority.get_guild_config_snapshot, guild_id, bot=self.bot
        )
        cfg_obj = GuildConfig.from_dict(cfg_dict or {}, cipher=None)
        if not cfg_obj.has_credentials():
            raise web.HTTPFound(
                f"/admin/servers/{quote(guild_id)}?err={quote('ER:LC server_key and authorization are not configured for this server.')}",
                headers=NO_STORE_HEADERS,
            )

        ok, error_message = await self.bot.erlc.run_command(
            cfg_obj.resolve_authorization(), cfg_obj.server_key, normalized
        )
        guild_rec = await self.bot.db.run(self.bot.db.get_license_guild, guild_id)
        license_id = guild_rec["license_id"] if guild_rec is not None else None

        await self.bot.db.run(
            self.bot.db.add_license_audit,
            actor=f"owner:{session.user_id}",
            action="admin_erlc_command",
            license_id=license_id,
            guild_id=guild_id,
            details={"command": normalized, "ok": ok, "error": error_message if not ok else ""},
        )
        if ok:
            await self.bot.db.run(
                self.authority.record_hosted_usage,
                license_id,
                guild_id,
                "admin:erlc_command",
            )
            raise web.HTTPFound(
                f"/admin/servers/{quote(guild_id)}?msg={quote(f'Sent in-game command: {normalized}')}",
                headers=NO_STORE_HEADERS,
            )

        raise web.HTTPFound(
            f"/admin/servers/{quote(guild_id)}?err={quote(f'ER:LC command failed: {error_message}')}",
            headers=NO_STORE_HEADERS,
        )

    async def handle_server_welcome_dm(self, request: web.Request) -> web.StreamResponse:
        session = await self._require_owner(request)
        guild_id = request.match_info["guild_id"].strip()
        if not guild_id.isdigit():
            raise web.HTTPNotFound(text="Invalid guild ID.", headers=NO_STORE_HEADERS)

        form = await request.post()
        self._verify_csrf(session, str(form.get("csrf_token", "")).strip())

        referer = request.headers.get("Referer", "")
        base_dest = (
            f"/admin/servers/{quote(guild_id)}"
            if f"/admin/servers/{guild_id}" in referer
            else "/admin/servers"
        )

        live_guild = self.bot.get_guild(int(guild_id))
        if live_guild is None:
            raise web.HTTPFound(
                f"{base_dest}?err={quote('Hosted bot is not currently in this server; cannot DM its owner.')}",
                headers=NO_STORE_HEADERS,
            )

        sent = await self.bot._send_guild_owner_welcome_dm(live_guild)
        guild_rec = await self.bot.db.run(self.bot.db.get_license_guild, guild_id)
        license_id = guild_rec["license_id"] if guild_rec is not None else None
        await self.bot.db.run(
            self.bot.db.add_license_audit,
            actor=f"owner:{session.user_id}",
            action="admin_welcome_dm",
            license_id=license_id,
            guild_id=guild_id,
            details={"ok": sent, "guild_name": live_guild.name},
        )
        if sent:
            raise web.HTTPFound(
                f"{base_dest}?msg={quote(f'Sent setup & license DM to the owner of {live_guild.name}.')}",
                headers=NO_STORE_HEADERS,
            )
        raise web.HTTPFound(
            f"{base_dest}?err={quote(f'Could not DM the owner of {live_guild.name} (DMs may be closed or owner unavailable).')}",
            headers=NO_STORE_HEADERS,
        )

    def _collect_broadcast_targets(
        self, scope: str
    ) -> dict[int, tuple[Any, list[str]]]:
        """Map unique Discord owner_id -> (owner_obj_or_None, [guild_names]) for hosted guilds."""
        targets: dict[int, tuple[Any, list[str]]] = {}
        for guild in list(self.bot.guilds):
            if scope == "licensed":
                if not self.bot.license.check_guild_access(guild.id).allowed:
                    continue
            owner_obj: Any = getattr(guild, "owner", None)
            owner_id = getattr(guild, "owner_id", None)
            if owner_id is None and owner_obj is not None:
                owner_id = getattr(owner_obj, "id", None)
            if not isinstance(owner_id, int):
                continue
            existing_owner, names = targets.get(owner_id, (None, []))
            if guild.name not in names:
                names.append(guild.name)
            targets[owner_id] = (existing_owner or owner_obj, names)
        return targets

    def _build_update_notice_dm(
        self,
        *,
        title: str,
        preview: str,
        action_required: str,
        changelog_url: str | None,
    ) -> tuple[discord.Embed, discord.ui.View]:
        owner_id, owner_name = self.bot._resolve_owner_contact()
        dm_url = f"https://discord.com/users/{owner_id}"
        bot_name = getattr(getattr(self.bot, "user", None), "display_name", None) or "Vector"

        embed = discord.Embed(
            title=f"🚀 Bot Update — {title[:200]}",
            description=preview[:3500],
            colour=discord.Colour.from_rgb(40, 31, 26),
            timestamp=datetime.now(timezone.utc),
        )
        if action_required:
            embed.add_field(
                name="🛠️ Action Required / What to Update",
                value=action_required[:1024],
                inline=False,
            )
        embed.set_footer(
            text=f"{bot_name} • Major Update Notice • Click Opt Out below anytime"
        )

        view = discord.ui.View(timeout=None)
        if changelog_url:
            view.add_item(
                discord.ui.Button(
                    label="View Full Changelog",
                    style=discord.ButtonStyle.link,
                    url=changelog_url,
                    emoji="📄",
                )
            )
        view.add_item(
            discord.ui.Button(
                label=f"Questions? DM {owner_name}",
                style=discord.ButtonStyle.link,
                url=dm_url,
                emoji="💬",
            )
        )
        view.add_item(UpdateDmOptOutButton(opted_out=False))
        return embed, view

    async def handle_updates_page(self, request: web.Request) -> web.StreamResponse:
        session = await self._require_owner(request)
        opted_out_ids = await self.bot.db.run(self.bot.db.list_update_dm_opt_outs)
        licensed_targets = {
            uid: val
            for uid, val in self._collect_broadcast_targets("licensed").items()
            if uid not in opted_out_ids
        }
        all_targets = {
            uid: val
            for uid, val in self._collect_broadcast_targets("all").items()
            if uid not in opted_out_ids
        }
        pending_drafts = await self.bot.db.run(
            self.bot.db.list_update_drafts, status="pending", limit=25
        )
        history = await self.bot.db.run(
            self.bot.db.list_license_audit,
            action="admin_update_broadcast",
            limit=25,
        )

        banner = ""
        if request.query.get("msg"):
            banner = f'<div class="alert alert-ok">{html.escape(request.query["msg"])}</div>'
        elif request.query.get("err"):
            banner = f'<div class="alert">{html.escape(request.query["err"])}</div>'

        draft_cards: list[str] = []
        for d in pending_drafts:
            did = html.escape(d["id"])
            sel_lic = "selected" if d["default_scope"] == "licensed" else ""
            sel_all = "selected" if d["default_scope"] == "all" else ""
            draft_cards.append(
                f"""
                <div class="card" style="border-color:rgba(235,88,22,.6);margin-bottom:16px;">
                  <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;">
                    <div>
                      <span style="display:inline-block;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:700;background:rgba(235,88,22,.18);color:#fdba74;margin-right:6px;">PENDING APPROVAL</span>
                      <span class="muted" style="font-size:12px;">Drafted {html.escape(_fmt_ago(d['created_at']))} by <code>{html.escape(d['created_by'])}</code></span>
                    </div>
                    <form method="post" action="/admin/updates/drafts/{did}/dismiss" style="display:inline;" onsubmit="return confirm('Dismiss this update draft without sending?');">
                      <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
                      <button class="btn btn-ghost" style="padding:5px 10px;font-size:12px;color:#fca5a5;" type="submit">🗑️ Dismiss</button>
                    </form>
                  </div>
                  <form method="post" action="/admin/updates/drafts/{did}/publish" style="display:flex;flex-direction:column;gap:12px;">
                    <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
                    <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px;">
                      <label style="display:flex;flex-direction:column;gap:5px;font-size:13px;">
                        <span>Update Title / Version</span>
                        <input type="text" name="title" required maxlength="180" value="{html.escape(d['title'])}" style="padding:9px 12px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
                      </label>
                      <label style="display:flex;flex-direction:column;gap:5px;font-size:13px;">
                        <span>Target Audience (when approving)</span>
                        <select name="scope" style="padding:9px 12px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
                          <option value="licensed" {sel_lic}>✅ Licensed / Active Server Owners ({len(licensed_targets)})</option>
                          <option value="all" {sel_all}>🌐 All Hosted Server Owners ({len(all_targets)})</option>
                        </select>
                      </label>
                    </div>
                    <label style="display:flex;flex-direction:column;gap:5px;font-size:13px;">
                      <span>Quick Preview / What's New</span>
                      <textarea name="preview" required rows="5" maxlength="3000" style="padding:10px 12px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);font-family:inherit;font-size:13px;">{html.escape(d['preview'])}</textarea>
                    </label>
                    <label style="display:flex;flex-direction:column;gap:5px;font-size:13px;">
                      <span>Action Required in <code>/setup</code> or Elsewhere (optional)</span>
                      <textarea name="action_required" rows="3" maxlength="1000" style="padding:10px 12px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);font-family:inherit;font-size:13px;">{html.escape(d['action_required'])}</textarea>
                    </label>
                    <label style="display:flex;flex-direction:column;gap:5px;font-size:13px;">
                      <span>Changelog / Release URL (optional)</span>
                      <input type="url" name="changelog_url" value="{html.escape(d['changelog_url'])}" placeholder="https://github.com/Joeysamf/Vector/releases" style="padding:9px 12px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
                    </label>
                    <div style="display:flex;gap:10px;flex-wrap:wrap;">
                      <button class="btn btn-accent" type="submit" name="mode" value="publish" onclick="return confirm('Approve and send this update notice to all selected server owners?');">✅ Approve &amp; Publish</button>
                      <button class="btn btn-ghost" type="submit" name="mode" value="test">🧪 Test DM to Me First</button>
                    </div>
                  </form>
                </div>
                """
            )

        pending_section = (
            f"""
            <div style="margin-bottom:24px;">
              <h3 style="margin:0 0 12px;">📝 Pending Update Notices ({len(pending_drafts)} Awaiting Approval)</h3>
              {"".join(draft_cards)}
            </div>
            """
            if draft_cards
            else ""
        )

        history_rows = "".join(
            f"""
            <tr>
              <td class="muted" style="font-size:12px;white-space:nowrap;">{_fmt_ts_html(h['timestamp'])}</td>
              <td style="font-weight:600;">{html.escape(str(h['details'].get('title', '—')))}</td>
              <td><code>{html.escape(str(h['details'].get('scope', '—')))}</code></td>
              <td><span style="color:#86efac;font-weight:700;">{int(h['details'].get('sent', 0))}</span> / {int(h['details'].get('total', 0))}</td>
              <td class="muted">{int(h['details'].get('failed', 0))}</td>
            </tr>
            """
            for h in history
        ) or '<tr><td colspan="5" class="muted" style="padding:16px;text-align:center;">No update notices have been sent yet.</td></tr>'

        body = f"""
        {self._admin_subnav("updates")}
        {banner}
        <div class="stats-grid">
          <div class="stat-card"><div class="stat-label">Pending Drafts</div><div class="stat-value">{len(pending_drafts)}</div></div>
          <div class="stat-card"><div class="stat-label">Unique Active Server Owners</div><div class="stat-value">{len(licensed_targets)}</div></div>
          <div class="stat-card"><div class="stat-label">All Unique Server Owners</div><div class="stat-value">{len(all_targets)}</div></div>
          <div class="stat-card"><div class="stat-label">Current Bot Version</div><div class="stat-value">v{html.escape(__version__)}</div></div>
        </div>

        {pending_section}

        <div class="card" style="margin-bottom:24px;">
          <details {"" if pending_drafts else "open"}>
            <summary style="cursor:pointer;font-weight:700;font-size:16px;">✍️ Compose Manual Update Notice</summary>
            <p class="muted" style="margin:8px 0 14px;font-size:13px;">
              DMs each unique server owner once (deduplicated across servers they own) with a preview of your update and any <code>/setup</code> or <code>/customize</code> changes they need to make.
            </p>
            <form method="post" action="/admin/updates/broadcast" style="display:flex;flex-direction:column;gap:14px;">
              <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
              <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px;">
                <label style="display:flex;flex-direction:column;gap:6px;font-size:13px;">
                  <span>Update Title / Version</span>
                  <input type="text" name="title" required maxlength="180" placeholder="e.g. v{html.escape(__version__)} — Live ER:LC Feeds &amp; Dashboard Upgrades" style="padding:9px 12px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
                </label>
                <label style="display:flex;flex-direction:column;gap:6px;font-size:13px;">
                  <span>Recipients</span>
                  <select name="scope" style="padding:9px 12px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
                    <option value="owner_test" selected>🧪 Test Send to Me Only (Preview DM)</option>
                    <option value="licensed">✅ Licensed / Active Server Owners ({len(licensed_targets)})</option>
                    <option value="all">🌐 All Hosted Server Owners ({len(all_targets)})</option>
                  </select>
                </label>
              </div>
              <label style="display:flex;flex-direction:column;gap:6px;font-size:13px;">
                <span>Quick Preview / What's New</span>
                <textarea name="preview" required rows="5" maxlength="3000" placeholder="• Added live ER:LC join/kill/modcall log feeds&#10;• Upgraded music player with loop modes &amp; DJ roles&#10;• New web dashboard settings editor" style="padding:10px 12px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);font-family:inherit;font-size:13px;"></textarea>
              </label>
              <label style="display:flex;flex-direction:column;gap:6px;font-size:13px;">
                <span>Action Required in <code>/setup</code> or Elsewhere (optional)</span>
                <textarea name="action_required" rows="4" maxlength="1000" placeholder="• Run /setup → Music &amp; Logs to select your ER:LC log channel and feeds&#10;• Run /customize to update your ticket banner (optional)" style="padding:10px 12px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);font-family:inherit;font-size:13px;"></textarea>
              </label>
              <label style="display:flex;flex-direction:column;gap:6px;font-size:13px;">
                <span>Changelog / Release URL (optional)</span>
                <input type="url" name="changelog_url" placeholder="https://github.com/Joeysamf/Vector/releases" style="padding:9px 12px;border-radius:8px;border:1px solid var(--border);background:rgba(5,5,7,0.85);color:var(--text);">
              </label>
              <div>
                <button class="btn btn-accent" type="submit" onclick="var sel=this.form.scope.value;if(sel!=='owner_test'){{return confirm('Send this update DM to all selected server owners?');}}return true;">📢 Send Update Notice</button>
              </div>
            </form>
          </details>
        </div>

        <div class="card" style="overflow-x:auto;">
          <h3 style="margin:0 0 8px;">Recent Update Broadcasts</h3>
          <table style="width:100%;border-collapse:collapse;font-size:13px;">
            <thead>
              <tr style="text-align:left;border-bottom:1px solid var(--border);color:var(--muted);font-size:12px;text-transform:uppercase;">
                <th style="padding:8px;">Sent At</th>
                <th style="padding:8px;">Update Title</th>
                <th style="padding:8px;">Audience</th>
                <th style="padding:8px;">Delivered</th>
                <th style="padding:8px;">Failed / Closed DMs</th>
              </tr>
            </thead>
            <tbody>{history_rows}</tbody>
          </table>
        </div>
        """
        return self._html_response(
            title="Broadcast Update — Owner Panel", body_html=body, session=session
        )

    async def _deliver_update_notice(
        self,
        *,
        session: DashboardSession,
        title: str,
        preview: str,
        action_required: str,
        changelog_url: str | None,
        scope: str,
    ) -> tuple[int, int, int]:
        if scope == "owner_test":
            targets: dict[int, tuple[Any, list[str]]] = {
                session.user_id: (None, ["Owner Preview"])
            }
            opted_out_skipped = 0
        else:
            raw_targets = self._collect_broadcast_targets(scope)
            opted_out_ids = await self.bot.db.run(self.bot.db.list_update_dm_opt_outs)
            targets = {
                uid: val
                for uid, val in raw_targets.items()
                if uid not in opted_out_ids
            }
            opted_out_skipped = len(raw_targets) - len(targets)

        if not targets:
            return 0, 0, 0

        sent = 0
        failed = 0
        items = list(targets.items())
        for idx, (uid, (owner_obj, _guild_names)) in enumerate(items):
            user_obj = owner_obj or self.bot.get_user(uid)
            if user_obj is None:
                try:
                    user_obj = await self.bot.fetch_user(uid)
                except discord.HTTPException:
                    user_obj = None
            if user_obj is None or not hasattr(user_obj, "send"):
                failed += 1
                continue

            embed, view = self._build_update_notice_dm(
                title=title,
                preview=preview,
                action_required=action_required,
                changelog_url=changelog_url,
            )
            try:
                await user_obj.send(embed=embed, view=view)
                sent += 1
            except (discord.Forbidden, discord.HTTPException):
                failed += 1

            if idx + 1 < len(items):
                await asyncio.sleep(0.35)

        total = len(items)
        await self.bot.db.run(
            self.bot.db.add_license_audit,
            actor=f"owner:{session.user_id}",
            action="admin_update_broadcast",
            details={
                "title": title,
                "scope": scope,
                "sent": sent,
                "failed": failed,
                "total": total,
                "opted_out_skipped": opted_out_skipped,
            },
        )
        return sent, failed, total

    async def handle_updates_broadcast(self, request: web.Request) -> web.StreamResponse:
        session = await self._require_owner(request)
        form = await request.post()
        self._verify_csrf(session, str(form.get("csrf_token", "")).strip())

        title = str(form.get("title", "")).strip()[:180]
        preview = str(form.get("preview", "")).strip()[:3000]
        action_required = str(form.get("action_required", "")).strip()[:1000]
        raw_url = str(form.get("changelog_url", "")).strip()
        scope = str(form.get("scope", "owner_test")).strip()
        if scope not in ("owner_test", "licensed", "all"):
            scope = "owner_test"

        if not title or not preview:
            raise web.HTTPFound(
                f"/admin/updates?err={quote('Both Update Title and Quick Preview are required.')}",
                headers=NO_STORE_HEADERS,
            )

        changelog_url: str | None = None
        if raw_url:
            if not is_valid_http_url(raw_url):
                raise web.HTTPFound(
                    f"/admin/updates?err={quote('Changelog URL must be a valid http:// or https:// link.')}",
                    headers=NO_STORE_HEADERS,
                )
            changelog_url = raw_url

        sent, failed, total = await self._deliver_update_notice(
            session=session,
            title=title,
            preview=preview,
            action_required=action_required,
            changelog_url=changelog_url,
            scope=scope,
        )
        if total == 0:
            raise web.HTTPFound(
                f"/admin/updates?err={quote('No matching server owners found for the selected audience.')}",
                headers=NO_STORE_HEADERS,
            )
        if scope == "owner_test":
            if sent:
                msg = f'Sent test preview DM for "{title}" to your Discord DMs.'
                raise web.HTTPFound(
                    f"/admin/updates?msg={quote(msg)}", headers=NO_STORE_HEADERS
                )
            raise web.HTTPFound(
                f"/admin/updates?err={quote('Could not deliver test preview DM to your Discord account (check DM privacy settings).')}",
                headers=NO_STORE_HEADERS,
            )

        summary = f'Sent update notice "{title}" to {sent}/{total} unique server owner(s)'
        if failed:
            summary += f" ({failed} had DMs closed or could not be reached)"
        summary += "."
        raise web.HTTPFound(
            f"/admin/updates?msg={quote(summary)}", headers=NO_STORE_HEADERS
        )

    async def handle_draft_publish(self, request: web.Request) -> web.StreamResponse:
        session = await self._require_owner(request)
        draft_id = request.match_info["draft_id"].strip()
        form = await request.post()
        self._verify_csrf(session, str(form.get("csrf_token", "")).strip())

        draft = await self.bot.db.run(self.bot.db.get_update_draft, draft_id)
        if draft is None:
            raise web.HTTPNotFound(text="Draft not found.", headers=NO_STORE_HEADERS)

        title = str(form.get("title", draft["title"])).strip()[:180]
        preview = str(form.get("preview", draft["preview"])).strip()[:3000]
        action_required = str(form.get("action_required", draft["action_required"])).strip()[:1000]
        raw_url = str(form.get("changelog_url", draft["changelog_url"])).strip()
        mode = str(form.get("mode", "publish")).strip()
        scope = str(form.get("scope", draft["default_scope"])).strip()
        if scope not in ("licensed", "all"):
            scope = "licensed"

        if not title or not preview:
            raise web.HTTPFound(
                f"/admin/updates?err={quote('Both Update Title and Quick Preview are required.')}",
                headers=NO_STORE_HEADERS,
            )

        changelog_url: str | None = None
        if raw_url:
            if not is_valid_http_url(raw_url):
                raise web.HTTPFound(
                    f"/admin/updates?err={quote('Changelog URL must be a valid http:// or https:// link.')}",
                    headers=NO_STORE_HEADERS,
                )
            changelog_url = raw_url

        if mode == "test":
            # Keep draft pending (saving any edits) while sending a preview DM to the owner
            await self.bot.db.run(
                self.bot.db.update_draft_status,
                draft_id,
                "pending",
                title=title,
                preview=preview,
                action_required=action_required,
                changelog_url=changelog_url or "",
            )
            sent, _, _ = await self._deliver_update_notice(
                session=session,
                title=title,
                preview=preview,
                action_required=action_required,
                changelog_url=changelog_url,
                scope="owner_test",
            )
            if sent:
                msg = f'Sent test preview DM for draft "{title}" to your Discord DMs.'
                raise web.HTTPFound(
                    f"/admin/updates?msg={quote(msg)}",
                    headers=NO_STORE_HEADERS,
                )
            raise web.HTTPFound(
                f"/admin/updates?err={quote('Could not deliver test preview DM to your Discord account.')}",
                headers=NO_STORE_HEADERS,
            )

        sent, failed, total = await self._deliver_update_notice(
            session=session,
            title=title,
            preview=preview,
            action_required=action_required,
            changelog_url=changelog_url,
            scope=scope,
        )
        if total == 0:
            raise web.HTTPFound(
                f"/admin/updates?err={quote('No matching server owners found for the selected audience; draft kept pending.')}",
                headers=NO_STORE_HEADERS,
            )
        await self.bot.db.run(
            self.bot.db.update_draft_status,
            draft_id,
            "published",
            title=title,
            preview=preview,
            action_required=action_required,
            changelog_url=changelog_url or "",
            published_at=time.time(),
        )
        summary = f'Approved & published "{title}" to {sent}/{total} unique server owner(s)'
        if failed:
            summary += f" ({failed} had DMs closed or could not be reached)"
        summary += "."
        raise web.HTTPFound(
            f"/admin/updates?msg={quote(summary)}", headers=NO_STORE_HEADERS
        )

    async def handle_draft_dismiss(self, request: web.Request) -> web.StreamResponse:
        session = await self._require_owner(request)
        draft_id = request.match_info["draft_id"].strip()
        form = await request.post()
        self._verify_csrf(session, str(form.get("csrf_token", "")).strip())

        updated = await self.bot.db.run(
            self.bot.db.update_draft_status, draft_id, "dismissed"
        )
        if updated is None:
            raise web.HTTPNotFound(text="Draft not found.", headers=NO_STORE_HEADERS)
        dismissed_title = updated["title"]
        msg = f'Dismissed draft "{dismissed_title}".'
        raise web.HTTPFound(
            f"/admin/updates?msg={quote(msg)}",
            headers=NO_STORE_HEADERS,
        )

    async def handle_server_unbind(self, request: web.Request) -> web.StreamResponse:
        session = await self._require_owner(request)
        guild_id = request.match_info["guild_id"].strip()
        form = await request.post()
        self._verify_csrf(session, str(form.get("csrf_token", "")).strip())

        await self.bot.db.run(
            self.authority.unbind_guild, guild_id, actor=f"owner:{session.user_id}"
        )
        raise web.HTTPFound(
            f"/admin/servers?msg={quote(f'Unbound server {guild_id} from its license key.')}",
            headers=NO_STORE_HEADERS,
        )

    async def handle_server_leave(self, request: web.Request) -> web.StreamResponse:
        session = await self._require_owner(request)
        guild_id = request.match_info["guild_id"].strip()
        form = await request.post()
        self._verify_csrf(session, str(form.get("csrf_token", "")).strip())

        guild_rec = await self.bot.db.run(
            self.authority.request_guild_leave, guild_id, actor=f"owner:{session.user_id}"
        )
        live_guild = self.bot.get_guild(int(guild_id)) if guild_id.isdigit() else None
        if live_guild is not None:
            try:
                await live_guild.leave()
                msg = f"Bot left hosted server {live_guild.name} ({guild_id})."
            except Exception as exc:
                msg = f"Marked leave & suspended, but Discord leave failed: {exc}"
        elif guild_rec is not None:
            msg = f"Queued force-leave for self-hosted server {guild_id}; will execute on next heartbeat."
        else:
            msg = "Server not found."
        raise web.HTTPFound(
            f"/admin/servers?msg={quote(msg)}", headers=NO_STORE_HEADERS
        )

    async def handle_backups_page(self, request: web.Request) -> web.StreamResponse:
        from erlc_bot.backups import (
            list_sqlite_backups,
            resolve_backup_dir,
            resolve_backup_interval_seconds,
            resolve_backup_retention,
        )

        session = await self._require_owner(request)
        backups = await self.bot.db.run(list_sqlite_backups, self.bot.db)
        backup_dir = resolve_backup_dir(self.bot.db.path)
        interval_hrs = int(round(resolve_backup_interval_seconds() / 3600.0))
        retention = resolve_backup_retention()
        flash = request.query.get("msg", "").strip()
        err = request.query.get("err", "").strip()
        flash_html = (
            f'<div class="alert alert-ok">{html.escape(flash)}</div>'
            if flash
            else (f'<div class="alert">{html.escape(err)}</div>' if err else "")
        )

        rows: list[str] = []
        for b in backups:
            size_kib = b["size_bytes"] / 1024.0
            fname = html.escape(b["filename"])
            rows.append(
                f"""
                <tr>
                  <td><code>{fname}</code></td>
                  <td>{size_kib:.1f} KiB</td>
                  <td>{_fmt_ts_html(b['created_at'])}</td>
                  <td style="white-space:nowrap;">
                    <a class="btn btn-ghost btn-sm" href="/admin/backups/{quote(b['filename'])}/download">⬇ Download</a>
                    <form method="post" action="/admin/backups/{quote(b['filename'])}/delete" style="display:inline;" onsubmit="return confirm('Delete backup {fname}?');">
                      <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
                      <button class="btn btn-ghost btn-sm" style="color:#fca5a5;" type="submit">Delete</button>
                    </form>
                  </td>
                </tr>
                """
            )

        body = f"""
        {self._admin_subnav("backups")}
        {flash_html}
        <div class="card" style="margin-bottom:16px;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;">
          <div>
            <h3 style="margin:0 0 4px;">🗄️ Automated SQLite Backups</h3>
            <p class="muted" style="margin:0;font-size:13px;">
              Online crash-safe <code>.backup()</code> snapshots compressed to <code>{html.escape(str(backup_dir))}</code>
              every <strong>{interval_hrs}h</strong> (retaining last <strong>{retention}</strong> backups).
            </p>
          </div>
          <form method="post" action="/admin/backups/create">
            <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
            <button class="btn btn-primary btn-sm" type="submit">＋ Create Backup Now</button>
          </form>
        </div>
        <div class="card">
          {
            f'<div class="table-wrap"><table><thead><tr><th>Filename</th><th>Size</th><th>Created</th><th>Actions</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>'
            if rows
            else '<div class="empty">No SQLite backups have been created yet. Click <strong>Create Backup Now</strong> above.</div>'
          }
        </div>
        """
        return self._html_response(
            title="SQLite Backups — Owner Panel",
            body_html=body,
            session=session,
        )

    async def handle_backup_create(self, request: web.Request) -> web.StreamResponse:
        from erlc_bot.backups import create_sqlite_backup, upload_backup_to_webhook

        session = await self._require_owner(request)
        form = await request.post()
        self._verify_csrf(session, str(form.get("csrf_token", "")).strip())
        info = await self.bot.db.run(create_sqlite_backup, self.bot.db, label="manual")
        uploaded = await upload_backup_to_webhook(info)
        msg = f"Created backup {info['filename']} ({info['size_bytes'] / 1024.0:.1f} KiB)."
        if uploaded:
            msg += " Uploaded to BACKUP_WEBHOOK_URL."
        raise web.HTTPFound(f"/admin/backups?msg={quote(msg)}", headers=NO_STORE_HEADERS)

    async def handle_backup_download(self, request: web.Request) -> web.StreamResponse:
        from pathlib import Path
        from erlc_bot.backups import resolve_backup_dir

        await self._require_owner(request)
        filename = request.match_info["filename"].strip()
        if "/" in filename or "\\" in filename or ".." in filename or not filename.endswith(".db.gz"):
            raise web.HTTPBadRequest(text="Invalid backup filename.", headers=NO_STORE_HEADERS)
        bdir = resolve_backup_dir(self.bot.db.path).resolve()
        target = (bdir / filename).resolve()
        try:
            target.relative_to(bdir)
        except ValueError:
            raise web.HTTPBadRequest(text="Invalid backup path.", headers=NO_STORE_HEADERS)
        if not target.is_file():
            raise web.HTTPNotFound(text="Backup file not found.", headers=NO_STORE_HEADERS)
        return web.Response(
            body=Path(target).read_bytes(),
            content_type="application/gzip",
            headers={
                **NO_STORE_HEADERS,
                "Content-Disposition": f'attachment; filename="{filename}"',
            },
        )

    async def handle_backup_delete(self, request: web.Request) -> web.StreamResponse:
        from erlc_bot.backups import delete_sqlite_backup

        session = await self._require_owner(request)
        form = await request.post()
        self._verify_csrf(session, str(form.get("csrf_token", "")).strip())
        filename = request.match_info["filename"].strip()
        deleted = await self.bot.db.run(delete_sqlite_backup, self.bot.db, filename)
        if not deleted:
            raise web.HTTPFound(
                f"/admin/backups?err={quote('Backup file not found.')}",
                headers=NO_STORE_HEADERS,
            )
        raise web.HTTPFound(
            f"/admin/backups?msg={quote(f'Deleted backup {filename}.')}",
            headers=NO_STORE_HEADERS,
        )


def register_admin_and_license_routes(
    app: web.Application, dashboard: TicketDashboardServer
) -> OwnerAdminPanel:
    """Mount /api/license/* and owner-only /admin/* routes onto the dashboard aiohttp app."""
    panel = OwnerAdminPanel(dashboard)
    # Self-hosted control plane API
    app.router.add_post("/api/license/validate", panel.handle_api_validate)
    app.router.add_post("/api/license/heartbeat", panel.handle_api_heartbeat)
    # Owner-only HTML control panel
    app.router.add_get("/admin", panel.handle_admin_home)
    app.router.add_post("/admin/keys/create", panel.handle_create_key)
    app.router.add_get("/admin/keys/{key_id}", panel.handle_key_detail)
    app.router.add_post("/admin/keys/{key_id}/update", panel.handle_update_key)
    app.router.add_post("/admin/keys/{key_id}/status", panel.handle_key_status)
    app.router.add_post("/admin/keys/{key_id}/delete", panel.handle_delete_key)
    app.router.add_post("/admin/keys/{key_id}/bind-guild", panel.handle_bind_guild)
    app.router.add_get("/admin/servers", panel.handle_servers_list)
    app.router.add_get("/admin/servers/{guild_id}", panel.handle_server_detail)
    app.router.add_post("/admin/servers/{guild_id}/access", panel.handle_server_access)
    app.router.add_post("/admin/servers/{guild_id}/config", panel.handle_server_config)
    app.router.add_post(
        "/admin/servers/{guild_id}/config-json", panel.handle_server_config_json
    )
    app.router.add_post(
        "/admin/servers/{guild_id}/erlc-command", panel.handle_server_erlc_command
    )
    app.router.add_post(
        "/admin/servers/{guild_id}/welcome-dm", panel.handle_server_welcome_dm
    )
    app.router.add_get("/admin/updates", panel.handle_updates_page)
    app.router.add_post("/admin/updates/broadcast", panel.handle_updates_broadcast)
    app.router.add_post(
        "/admin/updates/drafts/{draft_id}/publish", panel.handle_draft_publish
    )
    app.router.add_post(
        "/admin/updates/drafts/{draft_id}/dismiss", panel.handle_draft_dismiss
    )
    app.router.add_post("/admin/servers/{guild_id}/unbind", panel.handle_server_unbind)
    app.router.add_post("/admin/servers/{guild_id}/leave", panel.handle_server_leave)
    app.router.add_get("/admin/backups", panel.handle_backups_page)
    app.router.add_post("/admin/backups/create", panel.handle_backup_create)
    app.router.add_get("/admin/backups/{filename}/download", panel.handle_backup_download)
    app.router.add_post("/admin/backups/{filename}/delete", panel.handle_backup_delete)
    return panel
