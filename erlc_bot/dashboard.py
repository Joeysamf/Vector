from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import logging
import mimetypes
import os
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlencode

import aiohttp
from aiohttp import web
import discord

from erlc_bot.config import (
    DEFAULT_AUTO_HINT_MESSAGES,
    DEFAULT_AUTO_JOIN_PM_MESSAGE,
    VALID_ERLC_LOG_FEEDS,
    GuildConfig,
)
from erlc_bot.erlc_api import build_join_url
from erlc_bot.permissions import is_erlc_mod
from erlc_bot.site_pages import DEFAULT_PORTFOLIO_URL, render_bot_home_page
from erlc_bot.staff_shifts import format_duration_human
from erlc_bot.tickets import (
    _get_category_ticket_role_ids,
    get_guild_ticket_categories,
    parse_ticket_topic,
)
from erlc_bot.transcripts import (
    _format_iso_display,
    get_dashboard_base_url,
    render_transcript_html,
)
from erlc_bot.uploads import DEFAULT_UPLOADS_DIR
from erlc_bot.utils import is_bot_owner, is_valid_http_url
from erlc_bot.views import count_staff_players
from erlc_bot.web_push import render_push_notifications_card

if TYPE_CHECKING:
    from erlc_bot.admin_panel import OwnerAdminPanel
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

DISCORD_API_BASE = "https://discord.com/api/v10"
DISCORD_OAUTH_AUTHORIZE = "https://discord.com/oauth2/authorize"
DISCORD_OAUTH_TOKEN = f"{DISCORD_API_BASE}/oauth2/token"
SESSION_COOKIE_NAME = "erlc_dash_session"
STATE_COOKIE_NAME = "erlc_oauth_state"
NEXT_COOKIE_NAME = "erlc_oauth_next"
SESSION_TTL_SECONDS = 60 * 60 * 12  # 12 hours
DEFAULT_DASHBOARD_HOST = "0.0.0.0"
DEFAULT_DASHBOARD_PORT = 8787
MANAGE_GUILD_BIT = 0x20
ADMINISTRATOR_BIT = 0x8
DEFAULT_BOT_INVITE_PERMISSIONS = 281612805074000
DEFAULT_BOT_INVITE_URL = "https://invite.joeysamf.dev"
TRANSCRIPTS_PER_PAGE = 20
BOT_ICON_ASSET_PATH = Path(__file__).resolve().parent / "assets" / "bot_icon.jpg"
PWA_ICON_192_PATH = Path(__file__).resolve().parent / "assets" / "icon-192.png"
PWA_ICON_512_PATH = Path(__file__).resolve().parent / "assets" / "icon-512.png"
PWA_APPLE_ICON_PATH = Path(__file__).resolve().parent / "assets" / "apple-touch-icon.png"
PWA_SERVICE_WORKER_JS = """\
const CACHE_NAME = 'vector-pwa-v3';
const STATIC_ASSETS = [
  '/static/shared/theme.css?v=5',
  '/static/shared/fx.js?v=5',
  '/assets/icon-192.png',
  '/assets/icon-512.png',
  '/assets/bot-icon.jpg',
];

const OFFLINE_HTML = `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <meta name="theme-color" content="#050507">
  <title>Vector — Offline</title>
  <style>
    body{margin:0;min-height:100vh;display:grid;place-items:center;background:#050507;color:#f4f4f6;font-family:system-ui,-apple-system,sans-serif;padding:24px;text-align:center;}
    .box{max-width:420px;padding:32px 26px;border-radius:16px;background:rgba(255,255,255,0.04);border:1px solid rgba(255,255,255,0.1);}
    h1{margin:0 0 10px;font-size:20px;}
    p{margin:0 0 18px;color:#a1a1aa;font-size:14px;line-height:1.5;}
    button{background:#eb5816;color:#fff;border:0;border-radius:10px;padding:10px 18px;font-weight:600;cursor:pointer;}
  </style>
</head>
<body>
  <div class="box">
    <h1>You're offline</h1>
    <p>Vector needs an internet connection to load live ER:LC telemetry, tickets, and server settings.</p>
    <button type="button" onclick="location.reload()">Try again</button>
  </div>
</body>
</html>`;

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(STATIC_ASSETS)).catch(() => {})
  );
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    )
  );
  self.clients.claim();
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // Never cache OAuth, API endpoints, uploads, or authenticated mutations
  if (
    url.pathname.startsWith('/api/') ||
    url.pathname.startsWith('/auth/') ||
    url.pathname.startsWith('/uploads/')
  ) {
    return;
  }

  // Network-first for HTML navigations with clean offline fallback
  if (req.mode === 'navigate') {
    event.respondWith(
      fetch(req).catch(
        () => new Response(OFFLINE_HTML, { status: 503, headers: { 'Content-Type': 'text/html; charset=utf-8' } })
      )
    );
    return;
  }

  // Cache-first for static assets & icons
  if (url.pathname.startsWith('/static/') || url.pathname.startsWith('/assets/')) {
    event.respondWith(
      caches.match(req).then((cached) => {
        if (cached) return cached;
        return fetch(req).then((resp) => {
          if (resp && resp.status === 200) {
            const copy = resp.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(req, copy)).catch(() => {});
          }
          return resp;
        });
      })
    );
  }
});

self.addEventListener('push', (event) => {
  let data = {};
  try {
    data = event.data ? event.data.json() : {};
  } catch (_) {
    data = { title: 'Vector Alert', body: event.data ? event.data.text() : '' };
  }
  const title = data.title || 'Vector Alert';
  const options = {
    body: data.body || 'New ER:LC notification',
    icon: data.icon || '/assets/icon-192.png',
    badge: data.badge || '/assets/icon-192.png',
    tag: data.tag || 'vector-alert',
    data: { url: data.url || '/dashboard' },
  };
  event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const targetUrl = (event.notification.data && event.notification.data.url) || '/dashboard';
  event.waitUntil(
    clients.matchAll({ type: 'window', includeUncontrolled: true }).then((windowClients) => {
      for (const client of windowClients) {
        if (client.url.includes(targetUrl) && 'focus' in client) {
          return client.focus();
        }
      }
      if (clients.openWindow) {
        return clients.openWindow(targetUrl);
      }
      return undefined;
    })
  );
});
"""
SHARED_WEB_DIR = Path(__file__).resolve().parent / "web" / "shared"
_SHARED_STATIC_MIME: dict[str, str] = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
}
_SAFE_UPLOAD_FILENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_UPLOAD_CONTENT_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": (
        "default-src 'self'; "
        "img-src 'self' https: data:; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "script-src 'self' 'unsafe-inline'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self' https://discord.gg https://discord.com"
    ),
}

_WEEKDAY_LABELS: tuple[str, ...] = (
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
)


def _safe_sequence(obj: object) -> list[Any]:
    if isinstance(obj, (list, tuple, set)):
        return list(obj)
    return []


def list_guild_text_channels(guild: discord.Guild) -> list[tuple[int, str]]:
    """Return ``[(channel_id, name), ...]`` for text & announcement channels sorted by position."""
    seen: dict[int, tuple[int, str, int]] = {}
    allowed_types = {discord.ChannelType.text, discord.ChannelType.news}

    def _add(ch: Any, *, require_explicit_type: bool) -> None:
        cid = getattr(ch, "id", None)
        cname = getattr(ch, "name", None)
        if not isinstance(cid, int) or isinstance(cid, bool) or cid <= 0:
            return
        if not isinstance(cname, str) or not cname.strip():
            return
        ch_type = getattr(ch, "type", None)
        if require_explicit_type:
            is_text = isinstance(ch, discord.TextChannel) or ch_type in allowed_types
            if not is_text:
                return
        elif ch_type is not None and ch_type not in allowed_types:
            return
        raw_pos = getattr(ch, "position", 0)
        pos = raw_pos if isinstance(raw_pos, int) and not isinstance(raw_pos, bool) else 0
        if cid not in seen:
            seen[cid] = (pos, cname.strip(), cid)

    for ch in _safe_sequence(getattr(guild, "text_channels", None)):
        _add(ch, require_explicit_type=False)
    for ch in _safe_sequence(getattr(guild, "channels", None)):
        _add(ch, require_explicit_type=True)

    ordered = sorted(seen.values(), key=lambda item: (item[0], item[1].lower(), item[2]))
    return [(cid, name) for _pos, name, cid in ordered]


def list_guild_selectable_roles(guild: discord.Guild) -> list[tuple[int, str]]:
    """Return ``[(role_id, name), ...]`` for selectable guild roles (excluding ``@everyone``), sorted by position desc."""
    seen: dict[int, tuple[int, str, int]] = {}
    guild_id = getattr(guild, "id", None)
    for role in _safe_sequence(getattr(guild, "roles", None)):
        rid = getattr(role, "id", None)
        rname = getattr(role, "name", None)
        if not isinstance(rid, int) or isinstance(rid, bool) or rid <= 0:
            continue
        if not isinstance(rname, str) or not rname.strip():
            continue
        is_def_fn = getattr(role, "is_default", None)
        if callable(is_def_fn):
            try:
                if is_def_fn() is True:
                    continue
            except Exception:
                pass
        if rname.strip() == "@everyone":
            continue
        if isinstance(guild_id, int) and not isinstance(guild_id, bool) and rid == guild_id:
            continue
        raw_pos = getattr(role, "position", 0)
        pos = raw_pos if isinstance(raw_pos, int) and not isinstance(raw_pos, bool) else 0
        if rid not in seen:
            seen[rid] = (pos, rname.strip(), rid)

    ordered = sorted(seen.values(), key=lambda item: (-item[0], item[1].lower(), item[2]))
    return [(rid, name) for _pos, name, rid in ordered]


def render_channel_select_options(
    channels: list[tuple[int, str]],
    selected_id: int | None,
    *,
    none_label: str = "(None)",
) -> str:
    """Render HTML ``<option>`` tags for guild text/announcement channels."""
    opts: list[str] = [f'<option value="">{html.escape(none_label)}</option>']
    found = False
    for cid, cname in channels:
        sel = ""
        if selected_id is not None and cid == selected_id:
            sel = " selected"
            found = True
        opts.append(f'<option value="{cid}"{sel}>#{html.escape(cname)}</option>')
    if selected_id is not None and not found:
        opts.append(
            f'<option value="{selected_id}" selected>#unavailable-channel (saved)</option>'
        )
    return "".join(opts)


def render_role_select_options(
    roles: list[tuple[int, str]],
    selected_id: int | None,
    *,
    none_label: str = "(None)",
) -> str:
    """Render HTML ``<option>`` tags for selectable guild roles."""
    opts: list[str] = [f'<option value="">{html.escape(none_label)}</option>']
    found = False
    for rid, rname in roles:
        sel = ""
        if selected_id is not None and rid == selected_id:
            sel = " selected"
            found = True
        opts.append(f'<option value="{rid}"{sel}>@{html.escape(rname)}</option>')
    if selected_id is not None and not found:
        opts.append(
            f'<option value="{selected_id}" selected>@unavailable-role (saved)</option>'
        )
    return "".join(opts)


def _parse_optional_snowflake(raw: str, label: str) -> tuple[int | None, str | None]:
    cleaned = raw.strip()
    if not cleaned:
        return None, None
    if cleaned.isascii() and cleaned.isdigit():
        val = int(cleaned)
        if val > 0:
            return val, None
    return None, f"{label} must be a valid server selection."


def _parse_checkbox(form: Any, key: str) -> bool:
    return str(form.get(key, "")).strip().lower() in {"1", "true", "on", "yes"}


@dataclass
class DashboardSession:
    session_id: str
    user_id: int
    username: str
    global_name: str
    avatar_url: str | None
    guilds: list[dict[str, Any]]
    expires_at: float
    csrf_token: str = field(default_factory=lambda: secrets.token_urlsafe(24))


def _discord_avatar_url(user_id: int | str, avatar_hash: str | None) -> str | None:
    if not avatar_hash:
        return None
    ext = "gif" if avatar_hash.startswith("a_") else "png"
    return f"https://cdn.discordapp.com/avatars/{user_id}/{avatar_hash}.{ext}?size=128"


def _discord_guild_icon_url(guild_id: int | str, icon_hash: str | None) -> str | None:
    if not icon_hash:
        return None
    ext = "gif" if icon_hash.startswith("a_") else "png"
    return f"https://cdn.discordapp.com/icons/{guild_id}/{icon_hash}.{ext}?size=128"


def _has_manage_guild_perm(oauth_guild: dict[str, Any]) -> bool:
    if oauth_guild.get("owner"):
        return True
    try:
        perms = int(oauth_guild.get("permissions", 0))
    except (TypeError, ValueError):
        return False
    return bool((perms & ADMINISTRATOR_BIT) or (perms & MANAGE_GUILD_BIT))


def _safe_next_path(raw: str | None) -> str:
    if not raw:
        return "/dashboard"
    cleaned = raw.strip()
    if cleaned.startswith("/") and not cleaned.startswith("//") and "\n" not in cleaned and "\r" not in cleaned:
        return cleaned
    return "/dashboard"


@web.middleware
async def _security_headers_middleware(
    request: web.Request, handler: Any
) -> web.StreamResponse:
    try:
        response = await handler(request)
    except web.HTTPException as exc:
        for k, v in SECURITY_HEADERS.items():
            exc.headers.setdefault(k, v)
        raise
    for k, v in SECURITY_HEADERS.items():
        response.headers.setdefault(k, v)
    return response


def _layout_page(
    *,
    title: str,
    body_html: str,
    session: DashboardSession | None = None,
    is_owner: bool = False,
) -> str:
    portfolio_url = (
        os.getenv("PORTFOLIO_BASE_URL", DEFAULT_PORTFOLIO_URL).strip().rstrip("/")
        or DEFAULT_PORTFOLIO_URL
    )
    invite_url = (
        os.getenv("BOT_INVITE_URL", DEFAULT_BOT_INVITE_URL).strip()
        or DEFAULT_BOT_INVITE_URL
    )
    invite_btn = (
        f'<a class="nav-link" href="{html.escape(invite_url)}" '
        'target="_blank" rel="noopener noreferrer">Invite ↗</a>'
    )
    if session is not None:
        avatar = (
            f'<img class="nav-avatar" src="{html.escape(session.avatar_url)}" alt="">'
            if session.avatar_url
            else f'<div class="nav-avatar nav-avatar-fallback">{html.escape(session.global_name[:1].upper())}</div>'
        )
        owner_btn = (
            '<a class="nav-link" href="/admin">Admin</a>'
            if is_owner
            else ""
        )
        nav_right = f"""
        <div class="nav-user">
          <button type="button" class="nav-link" data-pwa-install="1" hidden>Install</button>
          <a class="nav-link" href="/">Home</a>
          <a class="nav-link" href="/dashboard">Servers</a>
          <a class="nav-link" href="/commands">Commands</a>
          <a class="nav-link" href="/servers">Library</a>
          {owner_btn}
          <a class="nav-link" href="/auth/logout">Log out</a>
          <span class="user-chip" title="{html.escape(session.global_name)}">{avatar}<span>{html.escape(session.global_name)}</span></span>
        </div>
        """
    else:
        nav_right = f"""
        <div class="nav-user">
          <button type="button" class="nav-link" data-pwa-install="1" hidden>Install</button>
          <a class="nav-link" href="/">Home</a>
          <a class="nav-link" href="/commands">Commands</a>
          <a class="nav-link" href="/servers">Library</a>
          {invite_btn}
          <a class="btn btn-sm btn-primary" href="/auth/login">Log in</a>
        </div>
        """

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="theme-color" content="#050507">
  <meta name="mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
  <meta name="apple-mobile-web-app-title" content="Vector">
  <link rel="manifest" href="/manifest.webmanifest">
  <link rel="icon" type="image/png" sizes="192x192" href="/assets/icon-192.png">
  <link rel="icon" type="image/jpeg" href="/assets/bot-icon.jpg">
  <link rel="apple-touch-icon" sizes="180x180" href="/assets/apple-touch-icon.png">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
  <link rel="stylesheet" href="/static/shared/theme.css?v=5">
  <title>{html.escape(title)}</title>
</head>
<body>
  <div class="bg-stage" aria-hidden="true"></div>
  <div class="bg-dots" aria-hidden="true"></div>
  <div class="bg-grain" aria-hidden="true"></div>
  <header class="site-nav-wrap">
    <nav class="site-nav" aria-label="Primary">
      <div class="nav-left">
        <a class="brand" href="/">
          <img class="brand-logo" src="/assets/bot-icon.jpg" alt="Vector">
          <span>Vector</span>
        </a>
        <span class="nav-sep" aria-hidden="true"></span>
        <a class="meta-pill" href="{html.escape(portfolio_url)}">← joeysamf.dev</a>
      </div>
      <button type="button" class="nav-menu-btn" data-nav-toggle="1" aria-label="Toggle navigation menu" aria-expanded="false" aria-controls="mobile-nav-menu">
        <span class="nav-menu-bars" aria-hidden="true"><span></span><span></span><span></span></span>
      </button>
      <div class="nav-drawer" id="mobile-nav-menu">
        {nav_right}
        <a class="btn btn-sm btn-ghost nav-mobile-only" href="{html.escape(portfolio_url)}">← joeysamf.dev</a>
      </div>
    </nav>
  </header>
  <main class="container">
    {body_html}
  </main>
  <footer class="site-footer">
    <span>joeysamf.dev</span>
    <nav class="footer-links" aria-label="Legal">
      <a href="{html.escape(portfolio_url)}">Portfolio</a>
      <a href="{html.escape(portfolio_url)}/terms-of-service">Terms of Service</a>
      <a href="{html.escape(portfolio_url)}/privacy-policy">Privacy Policy</a>
    </nav>
  </footer>
  <script src="/static/shared/fx.js?v=5" defer></script>
</body>
</html>"""


class TicketDashboardServer:
    """Embedded aiohttp web server for Discord OAuth2 dashboard, ER:LC config & transcripts."""

    def __init__(
        self,
        bot: ErlcBot,
        *,
        host: str | None = None,
        port: int | None = None,
        base_url: str | None = None,
        uploads_dir: Path | None = None,
    ) -> None:
        self.bot = bot
        self.host = host or os.getenv("DASHBOARD_HOST", DEFAULT_DASHBOARD_HOST).strip() or DEFAULT_DASHBOARD_HOST
        raw_port = port if port is not None else int(os.getenv("DASHBOARD_PORT", str(DEFAULT_DASHBOARD_PORT)))
        self.port = raw_port
        self.base_url = get_dashboard_base_url(base_url)
        self.uploads_dir = uploads_dir
        self._sessions: dict[str, DashboardSession] = {}
        self._oauth_states: dict[str, float] = {}
        self._fallback_secret = secrets.token_hex(32)
        self._public_stats_cache: dict[str, Any] | None = None
        self._public_stats_cached_at: float = 0.0
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._prune_task: asyncio.Task[None] | None = None
        self.admin_panel: OwnerAdminPanel | None = None
        self.app = self._build_app()

    def _client_id(self) -> str:
        env_id = os.getenv("DISCORD_CLIENT_ID", "").strip()
        if env_id:
            return env_id
        if self.bot.user is not None:
            return str(self.bot.user.id)
        return ""

    def _client_secret(self) -> str:
        return os.getenv("DISCORD_CLIENT_SECRET", "").strip()

    def _signing_key(self) -> bytes:
        raw = (
            os.getenv("DASHBOARD_SESSION_SECRET", "").strip()
            or self._client_secret()
            or os.getenv("CONFIG_ENCRYPTION_KEY", "").strip()
            or self._fallback_secret
        )
        return raw.encode("utf-8")

    def _sign_token(self, value: str) -> str:
        sig = hmac.new(self._signing_key(), value.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{value}.{sig}"

    def _verify_token(self, signed: str | None) -> str | None:
        if not signed or "." not in signed:
            return None
        value, sig = signed.rsplit(".", 1)
        expected = hmac.new(self._signing_key(), value.encode("utf-8"), hashlib.sha256).hexdigest()
        if hmac.compare_digest(sig, expected):
            return value
        return None

    def sign_transcript_share(self, transcript_id: str) -> str:
        """Create an HMAC signature allowing explicit read-only sharing of one transcript."""
        return hmac.new(
            self._signing_key(),
            f"share:{transcript_id}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:32]

    def _verify_transcript_share(self, transcript_id: str, token: str | None) -> bool:
        if not token:
            return False
        expected = self.sign_transcript_share(transcript_id)
        return hmac.compare_digest(token.strip(), expected)

    async def _save_session(self, session: DashboardSession) -> None:
        self._sessions[session.session_id] = session
        db = getattr(self.bot, "db", None)
        if db is not None:
            await db.run(
                db.save_session,
                session_id=session.session_id,
                user_id=session.user_id,
                username=session.username,
                global_name=session.global_name,
                avatar_url=session.avatar_url,
                guilds=session.guilds,
                csrf_token=session.csrf_token,
                expires_at=session.expires_at,
            )

    async def _get_session_async(self, request: web.Request) -> DashboardSession | None:
        raw = request.cookies.get(SESSION_COOKIE_NAME)
        sid = self._verify_token(raw)
        if not sid:
            return None

        session = self._sessions.get(sid)
        if session is not None:
            if session.expires_at < time.time():
                self._sessions.pop(sid, None)
                db = getattr(self.bot, "db", None)
                if db is not None:
                    await db.run(db.delete_session, sid)
                return None
            return session

        db = getattr(self.bot, "db", None)
        if db is None:
            return None

        row = await db.run(db.get_session, sid)
        if row is None:
            return None
        loaded = DashboardSession(
            session_id=row["session_id"],
            user_id=row["user_id"],
            username=row["username"],
            global_name=row["global_name"],
            avatar_url=row["avatar_url"],
            guilds=row["guilds"],
            expires_at=row["expires_at"],
            csrf_token=row["csrf_token"],
        )
        self._sessions[sid] = loaded
        return loaded

    async def _delete_session(self, sid: str) -> None:
        self._sessions.pop(sid, None)
        db = getattr(self.bot, "db", None)
        if db is not None:
            await db.run(db.delete_session, sid)

    def _prune_expired(self) -> None:
        now = time.time()
        for sid in [k for k, s in self._sessions.items() if s.expires_at < now]:
            self._sessions.pop(sid, None)
        for st in [k for k, exp in self._oauth_states.items() if exp < now]:
            self._oauth_states.pop(st, None)

    def _is_owner_session(self, session: DashboardSession | None) -> bool:
        license_gate = getattr(self.bot, "license", None)
        if license_gate is None or not license_gate.is_server or session is None:
            return False
        return bool(license_gate.is_owner(session.user_id))

    def _build_app(self) -> web.Application:
        app = web.Application(middlewares=[_security_headers_middleware])
        app.router.add_get("/", self.handle_home)
        app.router.add_get("/commands", self.handle_commands)
        app.router.add_get("/changelog", self.handle_changelog)
        app.router.add_get("/api/stats", self.handle_public_stats)
        app.router.add_get("/health", self.handle_health)
        app.router.add_get("/health/details", self.handle_health_details)
        app.router.add_get("/favicon.ico", self.handle_bot_icon)
        app.router.add_get("/assets/bot-icon.jpg", self.handle_bot_icon)
        app.router.add_get("/manifest.webmanifest", self.handle_pwa_manifest)
        app.router.add_get("/sw.js", self.handle_service_worker)
        app.router.add_get("/assets/icon-192.png", self.handle_pwa_icon_192)
        app.router.add_get("/assets/icon-512.png", self.handle_pwa_icon_512)
        app.router.add_get("/assets/apple-touch-icon.png", self.handle_apple_touch_icon)
        app.router.add_get("/apple-touch-icon.png", self.handle_apple_touch_icon)
        app.router.add_get("/static/shared/{name}", self.handle_shared_static)
        app.router.add_get("/uploads/{guild_id}/{filename}", self.handle_upload)
        app.router.add_get("/auth/login", self.handle_login)
        app.router.add_get("/auth/callback", self.handle_callback)
        app.router.add_get("/auth/logout", self.handle_logout)
        app.router.add_get("/dashboard", self.handle_server_list)
        app.router.add_get("/dashboard/{guild_id}", self.handle_guild_dashboard)
        app.router.add_post("/dashboard/{guild_id}/settings", self.handle_update_settings)
        app.router.add_get("/transcript/{transcript_id}", self.handle_transcript)
        app.router.add_get(
            "/transcript/{transcript_id}/asset/{asset_name}",
            self.handle_transcript_asset,
        )
        from erlc_bot.audit_log import register_audit_log_routes
        from erlc_bot.ban_appeals import register_ban_appeals_routes
        from erlc_bot.embed_builder import register_embed_builder_routes
        from erlc_bot.erlc_intel import register_erlc_intel_routes
        from erlc_bot.moderation import register_moderation_routes
        from erlc_bot.server_directory import register_server_directory_routes
        from erlc_bot.staff_apps import register_staff_apps_routes
        from erlc_bot.web_push import register_web_push_routes
        from erlc_bot.web_setup import WebSetup

        self.web_setup = WebSetup(self)
        self.web_setup.register(app)
        register_erlc_intel_routes(self, app)
        register_staff_apps_routes(self, app)
        register_embed_builder_routes(self, app)
        register_audit_log_routes(self, app)
        register_web_push_routes(self, app)
        register_moderation_routes(self, app)
        register_ban_appeals_routes(self, app)
        register_server_directory_routes(self, app)
        license_gate = getattr(self.bot, "license", None)
        if license_gate is not None and license_gate.is_server:
            from erlc_bot.admin_panel import register_admin_and_license_routes

            self.admin_panel = register_admin_and_license_routes(app, self)
        else:
            self.admin_panel = None
        return app

    async def _periodic_session_prune(self) -> None:
        while True:
            await asyncio.sleep(900)
            try:
                self._prune_expired()
                db = getattr(self.bot, "db", None)
                if db is not None:
                    await db.run(db.prune_expired_sessions)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("Periodic dashboard session prune failed", exc_info=True)

    async def start(self) -> None:
        if self._runner is not None:
            return
        self._runner = web.AppRunner(self.app, access_log=None)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.host, self.port)
        await self._site.start()
        if self._prune_task is None or self._prune_task.done():
            self._prune_task = asyncio.create_task(
                self._periodic_session_prune(), name="dashboard-session-prune"
            )
        logger.info(
            "Bot dashboard listening on http://%s:%s (public URL: %s)",
            self.host,
            self.port,
            self.base_url,
        )

    async def stop(self) -> None:
        if self._prune_task is not None:
            self._prune_task.cancel()
            try:
                await self._prune_task
            except asyncio.CancelledError:
                pass
            self._prune_task = None
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None

    async def handle_health(self, request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "guilds": len(self.bot.guilds)})

    async def handle_health_details(self, request: web.Request) -> web.Response:
        session = await self._get_session_async(request)
        if session is None or not is_bot_owner(session.user_id, self.bot):
            raise web.HTTPForbidden(text="Bot owner access required.")
        db = getattr(self.bot, "db", None)
        db_ms = await db.run(db.ping) if db is not None and hasattr(db, "ping") else None
        raw_lat = getattr(self.bot, "latency", None)
        gateway_ms = (
            round(raw_lat * 1000.0, 1)
            if isinstance(raw_lat, (int, float)) and raw_lat == raw_lat and raw_lat >= 0
            else None
        )
        erlc_client = getattr(self.bot, "erlc", None)
        erlc_diag = (
            erlc_client.rate_limit_status()
            if erlc_client is not None and hasattr(erlc_client, "rate_limit_status")
            else {}
        )
        music_mgr = getattr(self.bot, "music", None)
        voice_players = (
            sum(1 for p in music_mgr.players.values() if p.is_connected())
            if music_mgr is not None and hasattr(music_mgr, "players")
            else 0
        )
        return web.json_response(
            {
                "ok": True,
                "guilds": len(self.bot.guilds),
                "gateway_latency_ms": gateway_ms,
                "db_latency_ms": db_ms,
                "active_voice_players": voice_players,
                "cached_sessions": len(self._sessions),
                "erlc": erlc_diag,
            }
        )

    async def handle_bot_icon(self, request: web.Request) -> web.StreamResponse:
        if not BOT_ICON_ASSET_PATH.is_file():
            raise web.HTTPNotFound(text="Bot icon not found.")
        return web.Response(
            body=BOT_ICON_ASSET_PATH.read_bytes(),
            content_type="image/jpeg",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    async def handle_pwa_manifest(self, request: web.Request) -> web.StreamResponse:
        manifest = {
            "name": "Vector — ER:LC Dashboard",
            "short_name": "Vector",
            "description": (
                "Manage your ER:LC server, live telemetry, support tickets, "
                "staff applications, shifts, and announcements."
            ),
            "id": "/dashboard",
            "start_url": "/dashboard",
            "scope": "/",
            "display": "standalone",
            "orientation": "any",
            "background_color": "#050507",
            "theme_color": "#050507",
            "categories": ["games", "utilities", "productivity"],
            "icons": [
                {
                    "src": "/assets/icon-192.png",
                    "sizes": "192x192",
                    "type": "image/png",
                    "purpose": "any",
                },
                {
                    "src": "/assets/icon-512.png",
                    "sizes": "512x512",
                    "type": "image/png",
                    "purpose": "any",
                },
                {
                    "src": "/assets/icon-512.png",
                    "sizes": "512x512",
                    "type": "image/png",
                    "purpose": "maskable",
                },
            ],
            "shortcuts": [
                {
                    "name": "Servers Dashboard",
                    "short_name": "Dashboard",
                    "url": "/dashboard",
                },
                {
                    "name": "Home",
                    "short_name": "Home",
                    "url": "/",
                },
            ],
        }
        return web.json_response(
            manifest,
            content_type="application/manifest+json",
            headers={"Cache-Control": "public, max-age=3600"},
        )

    async def handle_service_worker(self, request: web.Request) -> web.StreamResponse:
        return web.Response(
            text=PWA_SERVICE_WORKER_JS,
            content_type="application/javascript",
            headers={
                "Cache-Control": "no-cache",
                "Service-Worker-Allowed": "/",
            },
        )

    def _serve_png_asset(self, path: Path) -> web.Response:
        if not path.is_file():
            raise web.HTTPNotFound(text="Icon not found.")
        return web.Response(
            body=path.read_bytes(),
            content_type="image/png",
            headers={"Cache-Control": "public, max-age=86400"},
        )

    async def handle_pwa_icon_192(self, request: web.Request) -> web.StreamResponse:
        return self._serve_png_asset(PWA_ICON_192_PATH)

    async def handle_pwa_icon_512(self, request: web.Request) -> web.StreamResponse:
        return self._serve_png_asset(PWA_ICON_512_PATH)

    async def handle_apple_touch_icon(self, request: web.Request) -> web.StreamResponse:
        return self._serve_png_asset(PWA_APPLE_ICON_PATH)

    async def handle_upload(self, request: web.Request) -> web.StreamResponse:
        guild_id = request.match_info["guild_id"]
        filename = request.match_info["filename"]

        if not guild_id.isascii() or not guild_id.isdigit():
            raise web.HTTPBadRequest(text="Invalid guild ID.")
        if (
            "/" in filename
            or "\\" in filename
            or ".." in filename
            or "\x00" in filename
            or not _SAFE_UPLOAD_FILENAME_RE.fullmatch(filename)
        ):
            raise web.HTTPBadRequest(text="Invalid filename.")

        ext = Path(filename).suffix.lower()
        content_type = _UPLOAD_CONTENT_TYPES.get(ext)
        if content_type is None:
            raise web.HTTPBadRequest(text="Unsupported image file type.")

        base_dir = (self.uploads_dir or DEFAULT_UPLOADS_DIR).resolve()
        guild_dir = (base_dir / guild_id).resolve()
        file_path = (guild_dir / filename).resolve()
        try:
            guild_dir.relative_to(base_dir)
            file_path.relative_to(guild_dir)
        except ValueError:
            raise web.HTTPBadRequest(text="Invalid upload path.")

        if not file_path.is_file():
            raise web.HTTPNotFound(text="Uploaded image not found.")

        return web.Response(
            body=file_path.read_bytes(),
            content_type=content_type,
            headers={"Cache-Control": "public, max-age=86400"},
        )

    async def handle_shared_static(self, request: web.Request) -> web.StreamResponse:
        name = request.match_info.get("name", "")
        if not name or "/" in name or "\\" in name or ".." in name:
            raise web.HTTPNotFound(text="Not found.")
        path = (SHARED_WEB_DIR / name).resolve()
        try:
            path.relative_to(SHARED_WEB_DIR.resolve())
        except ValueError:
            raise web.HTTPNotFound(text="Not found.")
        if not path.is_file():
            raise web.HTTPNotFound(text="Not found.")
        ctype = _SHARED_STATIC_MIME.get(path.suffix.lower())
        if not ctype:
            raise web.HTTPNotFound(text="Not found.")
        return web.Response(
            body=path.read_bytes(),
            headers={
                "Content-Type": ctype,
                "Cache-Control": "public, max-age=3600",
            },
        )

    def _get_public_bot_stats(self, *, ttl_seconds: float = 3600.0) -> dict[str, Any]:
        """Return public server/member/latency stats cached for ``ttl_seconds`` (1 hour)."""
        now = time.monotonic()
        cached = self._public_stats_cache
        if (
            cached is not None
            and (now - self._public_stats_cached_at) < ttl_seconds
            and not (cached["guild_count"] == 0 and len(self.bot.guilds) > 0)
        ):
            return dict(cached)

        guilds = list(self.bot.guilds)
        guild_count = len(guilds)
        member_count = sum(int(getattr(g, "member_count", 0) or 0) for g in guilds)
        raw_latency = getattr(self.bot, "latency", None)
        latency_ms = (
            int(round(raw_latency * 1000))
            if isinstance(raw_latency, (int, float))
            and raw_latency == raw_latency
            and raw_latency > 0
            else None
        )
        snapshot = {
            "guild_count": guild_count,
            "member_count": member_count,
            "latency_ms": latency_ms,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "refresh_interval_seconds": int(ttl_seconds),
        }
        self._public_stats_cache = snapshot
        self._public_stats_cached_at = now
        return dict(snapshot)

    async def handle_public_stats(self, request: web.Request) -> web.StreamResponse:
        from erlc_bot.site_pages import _format_count

        stats = self._get_public_bot_stats(ttl_seconds=3600.0)
        gc = int(stats["guild_count"])
        mc = int(stats["member_count"])
        lat = stats["latency_ms"]
        payload = {
            **stats,
            "servers_display": _format_count(gc) if gc > 0 else "Live",
            "members_display": _format_count(mc) if mc > 0 else "ER:LC",
            "ping_display": f"{lat}ms" if (isinstance(lat, int) and lat > 0) else "Online",
            "status_label": (
                f"online · {gc} server{'s' if gc != 1 else ''}" if gc > 0 else "online"
            ),
        }
        return web.json_response(
            payload,
            headers={"Cache-Control": "public, max-age=3600"},
        )

    def _collect_slash_commands(self) -> list[dict[str, Any]]:
        """Collect all registered slash commands and subcommands from bot.tree."""
        items: list[dict[str, Any]] = []

        def walk(cmd: Any, prefix: str = "", group_name: str = "General") -> None:
            if hasattr(cmd, "commands") and isinstance(getattr(cmd, "commands", None), list):
                next_prefix = f"{prefix} {cmd.name}".strip()
                grp = cmd.name.capitalize() if not prefix else group_name
                for sub in cmd.commands:
                    walk(sub, next_prefix, grp)
                return
            full_name = f"/{(prefix + ' ' + cmd.name).strip()}"
            desc = (getattr(cmd, "description", "") or "No description provided.").strip()
            params: list[str] = []
            for p in getattr(cmd, "parameters", []) or []:
                pname = getattr(p, "display_name", None) or getattr(p, "name", "")
                if pname:
                    params.append(f"<{pname}>" if getattr(p, "required", True) else f"[{pname}]")
            items.append({
                "name": full_name,
                "usage": f"{full_name} {' '.join(params)}".strip(),
                "description": desc,
                "group": group_name,
            })

        try:
            for top in self.bot.tree.get_commands():
                walk(top)
        except Exception:
            pass
        items.sort(key=lambda x: (x["group"].lower(), x["name"].lower()))
        return items

    async def handle_commands(self, request: web.Request) -> web.StreamResponse:
        session = await self._get_session_async(request)
        cmds = self._collect_slash_commands()
        groups = sorted({c["group"] for c in cmds})

        cat_btns = ['<button type="button" class="btn btn-sm btn-primary" data-cmd-cat="all">All</button>']
        for g in groups:
            cat_btns.append(
                f'<button type="button" class="btn btn-sm btn-ghost" data-cmd-cat="{html.escape(g.lower())}">{html.escape(g)}</button>'
            )

        cards: list[str] = []
        for c in cmds:
            hay = f"{c['name']} {c['usage']} {c['description']} {c['group']}".lower()
            cards.append(
                f'<div class="card" data-cmd-item="1" data-cmd-group="{html.escape(c["group"].lower())}" data-cmd-hay="{html.escape(hay)}" style="padding:16px 18px;gap:8px;">'
                f'<div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">'
                f'<code style="font-size:14px;font-weight:600;color:#fff;">{html.escape(c["usage"])}</code>'
                f'<span class="meta-pill">{html.escape(c["group"])}</span>'
                f'</div>'
                f'<div style="font-size:13.5px;color:var(--text-secondary);line-height:1.55;">{html.escape(c["description"])}</div>'
                f'</div>'
            )

        body = f"""
        <div style="display:flex;flex-direction:column;gap:18px;">
          <div style="display:flex;align-items:flex-end;justify-content:space-between;gap:14px;flex-wrap:wrap;">
            <div>
              <span class="meta-pill" style="margin-bottom:10px;">Slash Commands</span>
              <h1 style="margin:6px 0 6px;font-size:30px;letter-spacing:-0.03em;">Vector Commands</h1>
              <p style="margin:0;color:var(--text-secondary);font-size:14.5px;">Search every live slash command registered on Vector.</p>
            </div>
            <span id="cmd-match-count" class="meta-pill">{len(cmds)} commands</span>
          </div>

          <div class="card" style="padding:16px;gap:12px;">
            <input type="search" data-cmd-search="1" placeholder="Search commands, parameters, or descriptions..." autocomplete="off"
              style="width:100%;height:42px;padding:0 14px;border-radius:11px;border:1px solid var(--border-strong);background:rgba(5,5,8,0.7);color:var(--text);font-family:var(--font-sans);font-size:14px;outline:none;">
            <div style="display:flex;gap:8px;flex-wrap:wrap;">{"".join(cat_btns)}</div>
          </div>

          <div style="display:grid;grid-template-columns:repeat(auto-fill,minmax(310px,1fr));gap:12px;">
            {"".join(cards) if cards else '<div class="card">No slash commands loaded yet.</div>'}
          </div>
        </div>
        """
        return web.Response(
            text=_layout_page(
                title="Commands — Vector",
                body_html=body,
                session=session,
                is_owner=self._is_owner_session(session),
            ),
            content_type="text/html",
        )

    async def handle_changelog(self, request: web.Request) -> web.StreamResponse:
        session = await self._get_session_async(request)
        now = time.monotonic()
        cached = getattr(self, "_changelog_cache", None)
        commits: list[dict[str, str]] = []
        if cached and (now - cached[0]) < 900.0:
            commits = cached[1]
        else:
            try:
                timeout = aiohttp.ClientTimeout(total=6)
                async with aiohttp.ClientSession(timeout=timeout) as http:
                    async with http.get(
                        "https://api.github.com/repos/Joeysamf/Vector/commits?per_page=20",
                        headers={"Accept": "application/vnd.github+json", "User-Agent": "VectorDashboard/1.0"},
                    ) as resp:
                        if resp.status == 200:
                            raw = await resp.json()
                            for entry in raw if isinstance(raw, list) else []:
                                sha = str(entry.get("sha") or "")[:7]
                                commit = entry.get("commit") or {}
                                msg = str(commit.get("message") or "").splitlines()[0].strip()
                                date_iso = str(((commit.get("author") or {}).get("date")) or "")[:10]
                                url = str(entry.get("html_url") or f"https://github.com/Joeysamf/Vector/commit/{sha}")
                                if sha and msg:
                                    commits.append({"sha": sha, "message": msg, "date": date_iso, "url": url})
                            self._changelog_cache = (now, commits)
            except Exception:
                commits = cached[1] if cached else []

        rows: list[str] = []
        for c in commits:
            rows.append(
                f'<a class="card card-clickable" href="{html.escape(c["url"])}" target="_blank" rel="noopener noreferrer" style="padding:15px 18px;gap:6px;text-decoration:none;">'
                f'<div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">'
                f'<span style="font-size:14.5px;font-weight:600;color:var(--text);">{html.escape(c["message"])}</span>'
                f'<span class="meta-pill">{html.escape(c["sha"])} · {html.escape(c["date"])}</span>'
                f'</div>'
                f'</a>'
            )

        body = f"""
        <div style="display:flex;flex-direction:column;gap:18px;">
          <div style="display:flex;align-items:flex-end;justify-content:space-between;gap:14px;flex-wrap:wrap;">
            <div>
              <span class="meta-pill" style="margin-bottom:10px;">Updates</span>
              <h1 style="margin:6px 0 6px;font-size:30px;letter-spacing:-0.03em;">Vector Changelog</h1>
              <p style="margin:0;color:var(--text-secondary);font-size:14.5px;">Recent commits and improvements deployed to Vector.</p>
            </div>
            <a class="btn btn-sm btn-ghost" href="https://github.com/Joeysamf/Vector/commits/main" target="_blank" rel="noopener noreferrer">View on GitHub ↗</a>
          </div>
          <div style="display:flex;flex-direction:column;gap:10px;">
            {"".join(rows) if rows else '<div class="card">No recent commits available right now.</div>'}
          </div>
        </div>
        """
        return web.Response(
            text=_layout_page(
                title="Changelog — Vector",
                body_html=body,
                session=session,
                is_owner=self._is_owner_session(session),
            ),
            content_type="text/html",
        )

    async def handle_home(self, request: web.Request) -> web.StreamResponse:
        session = await self._get_session_async(request)
        stats = self._get_public_bot_stats(ttl_seconds=3600.0)

        return web.Response(
            text=render_bot_home_page(
                guild_count=int(stats["guild_count"]),
                member_count=int(stats["member_count"]),
                latency_ms=stats["latency_ms"],
                logged_in_user=session.global_name if session is not None else None,
                logged_in_avatar=session.avatar_url if session is not None else None,
                is_owner=self._is_owner_session(session),
            ),
            content_type="text/html",
        )

    async def handle_login(self, request: web.Request) -> web.StreamResponse:
        client_id = self._client_id()
        client_secret = self._client_secret()
        if not client_id or not client_secret:
            body = f"""
            <section class="hero">
              <h1>Discord Login Not Configured Yet</h1>
              <p>
                Set <code>DISCORD_CLIENT_SECRET</code> in <code>.env</code> and add
                <code>{html.escape(self.base_url)}/auth/callback</code> under
                <strong>OAuth2 → Redirects</strong> in the Discord Developer Portal, then restart the bot.
              </p>
              <a class="btn btn-ghost" href="/">Back Home</a>
            </section>
            """
            return web.Response(
                status=503,
                text=_layout_page(title="OAuth Setup Required", body_html=body),
                content_type="text/html",
            )

        self._prune_expired()
        db = getattr(self.bot, "db", None)
        if db is not None:
            await db.run(db.prune_expired_sessions)

        state = secrets.token_urlsafe(24)
        self._oauth_states[state] = time.time() + 600
        redirect_uri = f"{self.base_url}/auth/callback"
        next_path = _safe_next_path(request.query.get("next"))

        params = urlencode(
            {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": "identify guilds",
                "state": state,
            }
        )
        resp = web.HTTPFound(f"{DISCORD_OAUTH_AUTHORIZE}?{params}")
        secure = self.base_url.startswith("https://")
        resp.set_cookie(
            STATE_COOKIE_NAME,
            self._sign_token(state),
            httponly=True,
            samesite="Lax",
            secure=secure,
            max_age=600,
        )
        resp.set_cookie(
            NEXT_COOKIE_NAME,
            self._sign_token(next_path),
            httponly=True,
            samesite="Lax",
            secure=secure,
            max_age=600,
        )
        raise resp

    async def handle_callback(self, request: web.Request) -> web.StreamResponse:
        error = request.query.get("error")
        if error:
            body = f'<div class="alert">Discord login was cancelled or denied ({html.escape(error)}).</div><a class="btn btn-primary" href="/auth/login">Try Again</a>'
            return web.Response(
                status=400,
                text=_layout_page(title="Login Cancelled", body_html=body),
                content_type="text/html",
            )

        code = request.query.get("code", "").strip()
        state = request.query.get("state", "").strip()
        cookie_state = self._verify_token(request.cookies.get(STATE_COOKIE_NAME))
        state_exp = self._oauth_states.pop(state, None)
        if not code or not state or state != cookie_state or state_exp is None or state_exp < time.time():
            body = '<div class="alert">Invalid or expired login state. Please try logging in again.</div><a class="btn btn-primary" href="/auth/login">Log in with Discord</a>'
            return web.Response(
                status=400,
                text=_layout_page(title="Invalid Login State", body_html=body),
                content_type="text/html",
            )

        client_id = self._client_id()
        client_secret = self._client_secret()
        redirect_uri = f"{self.base_url}/auth/callback"

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as http:
                async with http.post(
                    DISCORD_OAUTH_TOKEN,
                    data={
                        "client_id": client_id,
                        "client_secret": client_secret,
                        "grant_type": "authorization_code",
                        "code": code,
                        "redirect_uri": redirect_uri,
                    },
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                ) as token_resp:
                    if token_resp.status != 200:
                        logger.warning("Discord OAuth token exchange failed: HTTP %s", token_resp.status)
                        raise ValueError("Token exchange failed")
                    token_data = await token_resp.json()

                access_token = token_data.get("access_token")
                if not isinstance(access_token, str) or not access_token:
                    raise ValueError("Missing access token")

                auth_headers = {"Authorization": f"Bearer {access_token}"}
                async with http.get(f"{DISCORD_API_BASE}/users/@me", headers=auth_headers) as me_resp:
                    if me_resp.status != 200:
                        raise ValueError("Failed to fetch user profile")
                    user_data = await me_resp.json()

                async with http.get(
                    f"{DISCORD_API_BASE}/users/@me/guilds", headers=auth_headers
                ) as guilds_resp:
                    if guilds_resp.status != 200:
                        raise ValueError("Failed to fetch user servers")
                    guilds_data = await guilds_resp.json()
        except Exception as exc:
            logger.warning("Discord OAuth callback error: %s", exc)
            body = '<div class="alert">Could not complete Discord login. Please try again.</div><a class="btn btn-primary" href="/auth/login">Retry Login</a>'
            return web.Response(
                status=502,
                text=_layout_page(title="Login Error", body_html=body),
                content_type="text/html",
            )

        uid = int(user_data["id"])
        username = str(user_data.get("username") or uid)
        global_name = str(user_data.get("global_name") or username)
        avatar_url = _discord_avatar_url(uid, user_data.get("avatar"))
        guilds_list = [g for g in guilds_data if isinstance(g, dict)] if isinstance(guilds_data, list) else []

        sid = secrets.token_urlsafe(24)
        session = DashboardSession(
            session_id=sid,
            user_id=uid,
            username=username,
            global_name=global_name,
            avatar_url=avatar_url,
            guilds=guilds_list,
            expires_at=time.time() + SESSION_TTL_SECONDS,
        )
        await self._save_session(session)

        next_target = _safe_next_path(
            self._verify_token(request.cookies.get(NEXT_COOKIE_NAME))
        )
        resp = web.HTTPFound(next_target)
        resp.del_cookie(STATE_COOKIE_NAME)
        resp.del_cookie(NEXT_COOKIE_NAME)
        resp.set_cookie(
            SESSION_COOKIE_NAME,
            self._sign_token(sid),
            httponly=True,
            samesite="Lax",
            secure=self.base_url.startswith("https://"),
            max_age=SESSION_TTL_SECONDS,
        )
        raise resp

    async def handle_logout(self, request: web.Request) -> web.StreamResponse:
        raw = request.cookies.get(SESSION_COOKIE_NAME)
        sid = self._verify_token(raw)
        if sid:
            await self._delete_session(sid)
        resp = web.HTTPFound("/")
        resp.del_cookie(SESSION_COOKIE_NAME)
        raise resp

    async def _resolve_guild_member(
        self, guild: discord.Guild, user_id: int
    ) -> tuple[discord.Member | None, bool]:
        """Return ``(member, fetch_attempted_and_missing)`` using cache + REST fallback."""
        member = guild.get_member(user_id) if hasattr(guild, "get_member") else None
        if member is not None:
            return member, False

        fetch_fn = getattr(guild, "fetch_member", None)
        if callable(fetch_fn):
            try:
                fetched = await fetch_fn(user_id)
                return fetched, False
            except discord.NotFound:
                return None, True
            except discord.HTTPException:
                return None, False
        return None, False

    async def _allowed_categories_for_user_async(
        self,
        guild: discord.Guild,
        user_id: int,
        oauth_guild: dict[str, Any] | None,
    ) -> tuple[bool, bool, set[str] | None]:
        """Return ``(is_admin, is_staff, allowed_categories)`` verified against live guild state.

        ``allowed_categories is None`` means full staff/admin visibility across all categories.
        An empty set means regular member (only sees tickets they opened).
        """
        if is_bot_owner(user_id, self.bot):
            return True, True, None

        member, confirmed_not_in_guild = await self._resolve_guild_member(guild, user_id)

        if confirmed_not_in_guild:
            return False, False, set()

        # Live member object is authoritative so demoted staff lose access immediately
        if member is not None:
            if getattr(member.guild_permissions, "manage_guild", False) or getattr(
                member.guild_permissions, "administrator", False
            ):
                return True, True, None

            config = self.bot.config_store.get(guild.id)
            guild_categories = get_guild_ticket_categories(config)
            member_role_ids = {r.id for r in getattr(member, "roles", [])}
            allowed: set[str] = set()
            for cat_key in guild_categories:
                cat_roles = _get_category_ticket_role_ids(config, cat_key)
                if cat_roles:
                    if member_role_ids.intersection(cat_roles):
                        allowed.add(cat_key)
                elif config is not None and (
                    is_erlc_mod(member, config, bot=self.bot) or config.is_authorized(member)
                ):
                    allowed.add(cat_key)

            if allowed:
                return False, True, allowed
            return False, False, set()

        # Fallback only if guild doesn't expose fetch_member (e.g., partial cache / test stub)
        if oauth_guild is not None and _has_manage_guild_perm(oauth_guild):
            return True, True, None
        return False, False, set()

    async def _resolve_guild_access(
        self,
        guild: discord.Guild,
        user_id: int,
        oauth_guild: dict[str, Any] | None,
    ) -> tuple[bool, bool]:
        """Return ``(is_staff, is_admin)`` verified against live guild state."""
        is_admin, is_staff, _allowed = await self._allowed_categories_for_user_async(
            guild, user_id, oauth_guild
        )
        return is_staff, is_admin

    def _collect_open_tickets(
        self,
        guild: discord.Guild,
        *,
        user_id: int,
        allowed_categories: set[str] | None,
        category_filter: str = "all",
    ) -> list[dict[str, Any]]:
        config = self.bot.config_store.get(guild.id)
        guild_categories = get_guild_ticket_categories(config)
        tickets: list[dict[str, Any]] = []
        for ch in getattr(guild, "text_channels", None) or []:
            parsed = parse_ticket_topic(getattr(ch, "topic", None))
            if parsed is None:
                continue
            owner_id, cat_key = parsed
            if allowed_categories is not None and owner_id != user_id and cat_key not in allowed_categories:
                continue
            if category_filter != "all" and cat_key != category_filter:
                continue
            cat = guild_categories.get(cat_key)
            owner_member = guild.get_member(owner_id) if hasattr(guild, "get_member") else None
            owner_name = (
                str(owner_member.display_name)
                if owner_member is not None
                else f"User {owner_id}"
            )
            created_at = getattr(ch, "created_at", None)
            created_iso = created_at.isoformat() if created_at is not None else None
            tickets.append(
                {
                    "channel_id": ch.id,
                    "channel_name": ch.name,
                    "category_key": cat_key,
                    "category_label": cat.label if cat else cat_key,
                    "category_emoji": cat.emoji if cat else "🎫",
                    "owner_id": owner_id,
                    "owner_name": owner_name,
                    "created_display": _format_iso_display(created_iso),
                    "jump_url": f"https://discord.com/channels/{guild.id}/{ch.id}",
                }
            )
        return tickets

    async def handle_server_list(self, request: web.Request) -> web.StreamResponse:
        session = await self._get_session_async(request)
        if session is None:
            raise web.HTTPFound("/")

        bot_guilds_by_id = {g.id: g for g in self.bot.guilds}
        with_bot: list[tuple[dict[str, Any], discord.Guild]] = []
        without_bot: list[dict[str, Any]] = []

        for g in session.guilds:
            try:
                gid = int(g["id"])
            except (KeyError, TypeError, ValueError):
                continue
            bot_guild = bot_guilds_by_id.get(gid)
            if bot_guild is not None:
                with_bot.append((g, bot_guild))
            else:
                without_bot.append(g)

        client_id = self._client_id()
        with_bot_cards: list[str] = []
        for og, bg in with_bot:
            name = html.escape(str(og.get("name") or bg.name))
            icon_url = _discord_guild_icon_url(bg.id, og.get("icon"))
            icon_html = (
                f'<img class="guild-img" src="{html.escape(icon_url)}" alt="">'
                if icon_url
                else f'<div class="guild-fallback">{html.escape((str(og.get("name") or "?"))[:2].upper())}</div>'
            )
            is_admin, is_staff, allowed_cats = await self._allowed_categories_for_user_async(
                bg, session.user_id, og
            )
            open_count = len(
                self._collect_open_tickets(bg, user_id=session.user_id, allowed_categories=allowed_cats)
            )
            _, closed_count = await self.bot.transcript_store.list_for_guild_async(
                bg.id,
                owner_id=None if is_staff else session.user_id,
                allowed_categories=allowed_cats,
                viewer_user_id=session.user_id,
                page=1,
                per_page=1,
            )
            if is_admin:
                role_pill = '<span class="pill pill-accent">Admin</span>'
            elif is_staff:
                role_pill = '<span class="pill pill-accent">Staff</span>'
            else:
                role_pill = '<span class="pill">Member</span>'

            license_gate = getattr(self.bot, "license", None)
            needs_setup_activation = (
                is_admin
                and license_gate is not None
                and getattr(license_gate, "is_server", False)
                and not license_gate.check_guild_access(bg.id, feature="dashboard").allowed
                and license_gate.can_run_setup(bg.id)
            )
            if needs_setup_activation:
                card_actions = (
                    f'<a class="btn btn-primary" href="/setup/{bg.id}" style="flex:1;text-align:center;">'
                    'Complete Setup &amp; Activate →</a>'
                )
            else:
                setup_btn = (
                    f'<a class="btn btn-ghost" href="/setup/{bg.id}">⚙️ Setup</a>'
                    if is_admin
                    else ""
                )
                card_actions = (
                    f'<a class="btn btn-accent" href="/dashboard/{bg.id}" style="flex:1;text-align:center;">Open Dashboard →</a>'
                    f'{setup_btn}'
                )

            with_bot_cards.append(
                f"""
                <div class="card card-clickable">
                  <div class="card-top">
                    {icon_html}
                    <div>
                      <div class="card-title">{name}</div>
                      <div class="pills">
                        <span class="pill pill-open">{open_count} Open</span>
                        <span class="pill">{closed_count} Transcript{"s" if closed_count != 1 else ""}</span>
                        {role_pill}
                      </div>
                    </div>
                  </div>
                  <div style="display:flex;gap:8px;flex-wrap:wrap;">
                    {card_actions}
                  </div>
                </div>
                """
            )

        other_cards: list[str] = []
        for og in without_bot:
            gid_str = str(og.get("id", ""))
            name = html.escape(str(og.get("name") or "Server"))
            icon_url = _discord_guild_icon_url(gid_str, og.get("icon"))
            icon_html = (
                f'<img class="guild-img" src="{html.escape(icon_url)}" alt="">'
                if icon_url
                else f'<div class="guild-fallback">{html.escape((str(og.get("name") or "?"))[:2].upper())}</div>'
            )
            if client_id and _has_manage_guild_perm(og):
                invite_url = (
                    f"https://discord.com/oauth2/authorize?client_id={client_id}"
                    f"&guild_id={gid_str}&permissions={DEFAULT_BOT_INVITE_PERMISSIONS}"
                    f"&integration_type=0&scope=bot+applications.commands"
                )
                action_html = f'<a class="btn btn-ghost" href="{html.escape(invite_url)}" target="_blank" rel="noopener noreferrer">Add Bot to Server ↗</a>'
            else:
                action_html = '<span class="muted" style="font-size:13px;">Bot not installed in this server</span>'
            other_cards.append(
                f"""
                <div class="card" style="opacity:0.78;">
                  <div class="card-top">
                    {icon_html}
                    <div>
                      <div class="card-title">{name}</div>
                    </div>
                  </div>
                  {action_html}
                </div>
                """
            )

        with_bot_html = (
            f'<div class="grid">{"".join(with_bot_cards)}</div>'
            if with_bot_cards
            else '<div class="empty">None of your Discord servers have this bot installed yet.</div>'
        )
        other_section = (
            f"""
            <div class="section-head" style="margin-top:42px;">
              <h2>Other Servers You're In ({len(other_cards)})</h2>
            </div>
            <div class="grid">{"".join(other_cards)}</div>
            """
            if other_cards
            else ""
        )

        body = f"""
        <div class="section-head">
          <h2>Your Servers with the Bot ({len(with_bot_cards)})</h2>
          <span class="muted" style="font-size:14px;">Select a server to manage settings, ER:LC status, and tickets</span>
        </div>
        {with_bot_html}
        {other_section}
        """
        return web.Response(
            text=_layout_page(
                title="Select a Server — Vector Dashboard",
                body_html=body,
                session=session,
                is_owner=self._is_owner_session(session),
            ),
            content_type="text/html",
        )

    async def _render_live_status_section(self, config: GuildConfig | None) -> str:
        if config is None or not config.has_credentials():
            return ""
        data = await self.bot.erlc.fetch_server_status(
            config.resolve_authorization(), config.server_key, use_cache=True
        )
        if not isinstance(data, dict):
            return '<div class="alert" style="margin-bottom:0;">ER:LC server status is currently unavailable (server offline or API unreachable).</div>'

        cur_players = int(data.get("CurrentPlayers") or 0)
        max_players = max(60, int(data.get("MaxPlayers") or 60))
        cap_pct = min(100, max(0, round((cur_players / max_players) * 100))) if max_players else 0
        queue = data.get("Queue")
        queue_count = len(queue) if isinstance(queue, list) else 0
        staff_count = count_staff_players(data)
        join_key = config.resolve_join_key(data)

        if join_key:
            join_tile = (
                f'<a class="ov-tile ov-tile-link" href="{html.escape(build_join_url(join_key))}" '
                f'target="_blank" rel="noopener noreferrer" title="Launch ER:LC server">'
                f'<div class="stat-label">Join Code</div>'
                f'<div class="ov-tile-val mono">{html.escape(join_key)} <span class="ov-tile-arrow">↗</span></div>'
                f'</a>'
            )
        else:
            join_tile = (
                '<div class="ov-tile">'
                '<div class="stat-label">Join Code</div>'
                '<div class="ov-tile-val mono">N/A</div>'
                '</div>'
            )

        live_dot = '<span class="status-dot"></span>' if cur_players > 0 else ""

        return f"""
        <div class="card ov-erlc-card">
          <div class="ov-telemetry-grid">
            <div class="ov-tile">
              <div class="stat-label">Players Online</div>
              <div class="ov-tile-val">{live_dot}{cur_players} / {max_players}</div>
            </div>
            <div class="ov-tile">
              <div class="stat-label">Staff In-Game</div>
              <div class="ov-tile-val">{staff_count}</div>
            </div>
            <div class="ov-tile">
              <div class="stat-label">Join Queue</div>
              <div class="ov-tile-val">{queue_count}</div>
            </div>
            {join_tile}
          </div>
          <div class="ov-cap-row">
            <div class="ov-cap-track"><div class="ov-cap-fill" style="width:{cap_pct}%;"></div></div>
            <span class="ov-cap-pct">{cap_pct}% capacity</span>
          </div>
        </div>
        """

    async def _render_server_stats_panel(
        self, guild: discord.Guild, config: GuildConfig | None
    ) -> str:
        raw_members = getattr(guild, "member_count", None)
        if isinstance(raw_members, int) and not isinstance(raw_members, bool):
            member_count = max(0, raw_members)
        else:
            members = getattr(guild, "members", None)
            member_count = len(members) if isinstance(members, (list, tuple, set)) else 0

        boosts = getattr(guild, "premium_subscription_count", None)
        boosts_count = int(boosts) if isinstance(boosts, int) and not isinstance(boosts, bool) else 0
        boost_tier = getattr(guild, "premium_tier", None)
        tier_label = f"Level {boost_tier}" if isinstance(boost_tier, int) and not isinstance(boost_tier, bool) else "Level 0"

        channels = getattr(guild, "channels", None)
        channel_count = len(channels) if isinstance(channels, (list, tuple, set)) else 0
        roles = getattr(guild, "roles", None)
        role_count = max(0, len(roles) - 1) if isinstance(roles, (list, tuple, set)) else 0

        erlc_html = ""
        if config is not None and config.has_credentials():
            data = await self.bot.erlc.fetch_server_status(
                config.resolve_authorization(), config.server_key, use_cache=True
            )
            if isinstance(data, dict):
                server_name = html.escape(config.resolve_server_name(data))
                cur_players = int(data.get("CurrentPlayers") or 0)
                max_players = max(60, int(data.get("MaxPlayers") or 60))
                queue = data.get("Queue")
                queue_count = len(queue) if isinstance(queue, list) else 0
                staff_count = count_staff_players(data)
                join_key = config.resolve_join_key(data)
                state_raw = (config.session_state or "idle").strip().lower()
                state_pill_cls = "pill-open" if state_raw in {"online", "ssu", "active", "open"} else "pill-accent"
                join_btn = (
                    f'<a class="btn btn-primary btn-sm" href="{html.escape(build_join_url(join_key))}" '
                    f'target="_blank" rel="noopener noreferrer">Join ({html.escape(join_key)}) ↗</a>'
                    if join_key
                    else ""
                )
                erlc_html = f"""
                <div class="section-head" style="margin-top:0;">
                  <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
                    <h2>ER:LC Live Server — {server_name}</h2>
                    <span class="pill {state_pill_cls}">{html.escape(state_raw.upper())}</span>
                  </div>
                  {join_btn}
                </div>
                <div class="stats-grid">
                  <div class="stat-card"><div class="stat-label">Players Online</div><div class="stat-value">{cur_players} / {max_players}</div></div>
                  <div class="stat-card"><div class="stat-label">Staff In-Game</div><div class="stat-value">{staff_count}</div></div>
                  <div class="stat-card"><div class="stat-label">Join Queue</div><div class="stat-value">{queue_count}</div></div>
                  <div class="stat-card"><div class="stat-label">Join Code</div><div class="stat-value mono">{html.escape(join_key) if join_key else 'N/A'}</div></div>
                </div>
                """
            else:
                erlc_html = """
                <div class="section-head" style="margin-top:0;">
                  <h2>ER:LC Live Server</h2>
                  <span class="pill">OFFLINE</span>
                </div>
                <div class="alert alert-info">ER:LC server status is currently unavailable or the server is offline.</div>
                """

        schedule_html = ""
        schedule_text = (config.schedule_text or "").strip() if config is not None else ""
        if schedule_text:
            schedule_html = f"""
            <div class="card" style="margin-top:14px;">
              <div class="stat-label">Session Schedule</div>
              <div style="font-size:13.5px;line-height:1.6;white-space:pre-wrap;color:var(--text-secondary);">{html.escape(schedule_text)}</div>
            </div>
            """

        discord_margin = "26px" if erlc_html else "0"
        return f"""
        {erlc_html}
        <div class="section-head" style="margin-top:{discord_margin};">
          <h2>Discord Server Stats</h2>
        </div>
        <div class="stats-grid">
          <div class="stat-card">
            <div class="stat-label">Members</div>
            <div class="stat-value">{member_count:,}</div>
          </div>
          <div class="stat-card">
            <div class="stat-label">Server Boosts</div>
            <div class="stat-value">{boosts_count} <span class="muted" style="font-size:13px;font-weight:500;">({html.escape(tier_label)})</span></div>
          </div>
          <div class="stat-card">
            <div class="stat-label">Channels</div>
            <div class="stat-value">{channel_count:,}</div>
          </div>
          <div class="stat-card">
            <div class="stat-label">Roles</div>
            <div class="stat-value">{role_count:,}</div>
          </div>
        </div>
        {schedule_html}
        """

    async def _render_staff_ops_summary(self, guild: discord.Guild) -> str:
        db = getattr(self.bot, "db", None)
        if db is None:
            return ""
        since_ts = time.time() - 7 * 86400
        active_shifts = await db.run(db.list_active_shifts, guild.id)
        leaderboard = await db.run(db.get_shift_leaderboard, guild.id, since_ts=since_ts, limit=8)
        sla = await db.run(db.get_ticket_sla_stats, guild.id)
        infractions = await db.run(db.list_infractions, guild.id, include_voided=False, limit=5)

        from erlc_bot.tickets_extras import get_guild_rating_summary

        rating_summary = await db.run(get_guild_rating_summary, db, guild.id)
        total_ratings = int(rating_summary.get("total_ratings") or 0)
        avg_rating = rating_summary.get("avg_rating")
        rating_display = (
            f"{float(avg_rating):.2f} ★ ({total_ratings})"
            if total_ratings > 0 and avg_rating is not None
            else "No ratings yet"
        )

        avg_resp = (
            format_duration_human(sla["avg_first_response"])
            if sla.get("avg_first_response") is not None
            else "N/A"
        )
        avg_dur = (
            format_duration_human(sla["avg_duration"])
            if sla.get("avg_duration") is not None
            else "N/A"
        )

        lb_rows = "".join(
            f"<tr><td><strong>{html.escape(e.username)}</strong></td>"
            f"<td>{e.shift_count}</td>"
            f"<td>{html.escape(format_duration_human(e.total_seconds))}</td></tr>"
            for e in leaderboard
        )
        lb_html = (
            f"""
            <div class="table-wrap" style="margin-top:12px;">
              <table>
                <thead><tr><th>Staff Member</th><th>Shifts (7d)</th><th>Total Time</th></tr></thead>
                <tbody>{lb_rows}</tbody>
              </table>
            </div>
            """
            if lb_rows
            else '<div class="empty" style="margin-top:12px;">No completed shifts recorded in the last 7 days.</div>'
        )
        return f"""
        <div class="section-head" style="margin-top:26px;">
          <h2>Staff Operations &amp; Ticket SLA</h2>
        </div>
        <div class="stats-grid">
          <div class="stat-card"><div class="stat-label">Staff On Duty</div><div class="stat-value">{len(active_shifts)}</div></div>
          <div class="stat-card"><div class="stat-label">Active Infractions (Recent)</div><div class="stat-value">{len(infractions)}</div></div>
          <div class="stat-card"><div class="stat-label">Avg First Response</div><div class="stat-value" style="font-size:16px;">{html.escape(avg_resp)}</div></div>
          <div class="stat-card"><div class="stat-label">Avg Ticket Duration</div><div class="stat-value" style="font-size:16px;">{html.escape(avg_dur)}</div></div>
          <div class="stat-card"><div class="stat-label">Ticket Satisfaction</div><div class="stat-value" style="font-size:16px;">{html.escape(rating_display)}</div></div>
        </div>
        {lb_html}
        """

    @staticmethod
    def _list_guild_text_channels(guild: discord.Guild) -> list[tuple[int, str]]:
        return list_guild_text_channels(guild)

    @staticmethod
    def _list_guild_selectable_roles(guild: discord.Guild) -> list[tuple[int, str]]:
        return list_guild_selectable_roles(guild)

    def _render_config_editor(
        self, guild: discord.Guild, config: GuildConfig | None, csrf_token: str
    ) -> str:
        guild_id = guild.id
        if config is None:
            return (
                '<div class="card">'
                '<div class="alert alert-info" style="margin-bottom:0;">'
                'Run <code>/setup</code> in Discord or open the Web Setup Wizard to link ER:LC credentials and unlock full dashboard settings.'
                '</div>'
                f'<div><a class="btn btn-primary" href="/setup/{guild_id}">Open Web Setup Wizard →</a></div>'
                '</div>'
            )

        feed_checks = []
        feed_labels = {
            "joinlogs": "Join / Leave Logs",
            "killlogs": "Kill Logs",
            "commandlogs": "In-Game Command Logs",
            "modcalls": "Mod Calls",
        }
        for key in VALID_ERLC_LOG_FEEDS:
            checked = "checked" if key in config.erlc_log_feeds else ""
            feed_checks.append(
                f'<label><input type="checkbox" name="erlc_log_feeds" value="{key}" {checked}> {feed_labels[key]}</label>'
            )

        per_cat_checked = "checked" if config.ticket_per_category_limit else ""
        modal_checked = "checked" if config.ticket_require_modal else ""
        auto_close_val = str(config.ticket_auto_close_hours) if config.ticket_auto_close_hours else ""

        guild_channels = self._list_guild_text_channels(guild)
        guild_roles = self._list_guild_selectable_roles(guild)

        suggestions_ch_opts = render_channel_select_options(
            guild_channels, config.suggestions_channel_id
        )
        quota_ch_opts = render_channel_select_options(
            guild_channels, config.quota_digest_channel_id
        )
        escalation_ch_opts = render_channel_select_options(
            guild_channels, config.infraction_escalation_channel_id
        )
        ratio_ch_opts = render_channel_select_options(
            guild_channels, config.staff_ratio_alert_channel_id
        )
        ratio_role_opts = render_role_select_options(
            guild_roles, config.staff_ratio_alert_role_id
        )

        weekday_opts = "".join(
            f'<option value="{idx}"{" selected" if config.quota_digest_weekday == idx else ""}>{label}</option>'
            for idx, label in enumerate(_WEEKDAY_LABELS)
        )
        hour_opts = "".join(
            f'<option value="{hr}"{" selected" if config.quota_digest_hour_utc == hr else ""}>{hr:02d}:00 UTC</option>'
            for hr in range(24)
        )

        quota_digest_checked = "checked" if config.quota_digest_enabled else ""
        auto_join_pm_checked = "checked" if config.auto_join_pm_enabled else ""
        auto_join_pm_text = config.auto_join_pm_message or ""
        auto_hint_checked = "checked" if config.auto_hint_enabled else ""
        auto_hint_mode_hint_sel = "selected" if config.auto_hint_mode != "message" else ""
        auto_hint_mode_msg_sel = "selected" if config.auto_hint_mode == "message" else ""
        auto_hint_messages_text = "\n".join(config.auto_hint_messages or [])
        auto_hint_placeholder = "\n".join(DEFAULT_AUTO_HINT_MESSAGES)
        staff_ratio_checked = "checked" if config.staff_ratio_alert_enabled else ""
        ticket_ratings_checked = "checked" if config.ticket_ratings_enabled else ""

        return f"""
        <div class="card">
          <div class="section-head" style="margin:0;">
            <div>
              <h2>Server Configuration &amp; Banners</h2>
              <div class="muted" style="font-size:13px;margin-top:3px;">Update session thresholds, banner artwork, ticket behavior, live log feeds, and v5 automation.</div>
            </div>
            <a class="btn btn-sm btn-accent" href="/setup/{guild_id}">Full Web Setup Wizard ↗</a>
          </div>
          <form method="post" action="/dashboard/{guild_id}/settings" style="display:flex;flex-direction:column;gap:18px;">
            <input type="hidden" name="csrf_token" value="{html.escape(csrf_token)}">
            <div class="form-grid">
              <div class="field">
                <label>SSV Vote Threshold (1-100)</label>
                <input class="input" type="number" min="1" max="100" name="vote_threshold" value="{config.vote_threshold}">
              </div>
              <div class="field">
                <label>Weekly Shift Quota (Minutes, 0 = Off)</label>
                <input class="input" type="number" min="0" max="10080" name="shift_quota_minutes" value="{config.shift_quota_minutes}">
              </div>
              <div class="field">
                <label>Ticket Auto-Close Inactivity (Hours, blank = Off)</label>
                <input class="input" type="number" min="1" max="720" name="ticket_auto_close_hours" value="{html.escape(auto_close_val)}" placeholder="Disabled">
              </div>
              <div class="field">
                <label>Status Banner URL</label>
                <input class="input" type="url" name="status_banner_url" value="{html.escape(config.status_banner_url or '')}" placeholder="https://...">
              </div>
              <div class="field">
                <label>Session Vote Banner URL (/ssv)</label>
                <input class="input" type="url" name="vote_banner_url" value="{html.escape(config.vote_banner_url or '')}" placeholder="https://...">
              </div>
              <div class="field">
                <label>Session Startup Banner URL (/ss)</label>
                <input class="input" type="url" name="session_banner_url" value="{html.escape(config.session_banner_url or '')}" placeholder="https://...">
              </div>
              <div class="field">
                <label>Session Shutdown Banner URL</label>
                <input class="input" type="url" name="shutdown_banner_url" value="{html.escape(config.shutdown_banner_url or '')}" placeholder="https://...">
              </div>
              <div class="field">
                <label>Session Reminder Banner URL (/su reminder)</label>
                <input class="input" type="url" name="reminder_banner_url" value="{html.escape(config.reminder_banner_url or '')}" placeholder="https://...">
              </div>
              <div class="field">
                <label>Ticket Support Banner URL</label>
                <input class="input" type="url" name="ticket_banner_url" value="{html.escape(config.ticket_banner_url or '')}" placeholder="https://...">
              </div>
              <div class="field">
                <label>Ticket Bottom Logo URL</label>
                <input class="input" type="url" name="ticket_logo_url" value="{html.escape(config.ticket_logo_url or '')}" placeholder="https://...">
              </div>
            </div>
            <div class="form-grid">
              <div class="field">
                <label>SSU Start Schedule</label>
                <textarea class="input" rows="3" name="schedule_text" placeholder="Monday - Friday: 3:00 PM ~ 4:00 PM">{html.escape(config.schedule_text or '')}</textarea>
              </div>
              <div class="field">
                <label>Status Card Footer Notice</label>
                <textarea class="input" rows="3" name="status_footer_text">{html.escape(config.status_footer_text or '')}</textarea>
              </div>
            </div>
            <div class="field">
              <label>Ticket Options</label>
              <div class="checks">
                <label><input type="checkbox" name="ticket_per_category_limit" value="1" {per_cat_checked}> Allow 1 open ticket per category</label>
                <label><input type="checkbox" name="ticket_require_modal" value="1" {modal_checked}> Require pre-open intake modal</label>
                <label><input type="checkbox" name="ticket_ratings_enabled" value="1" {ticket_ratings_checked}> Enable ticket close satisfaction rating DMs</label>
              </div>
            </div>
            <div class="field">
              <label>ER:LC Live Server Log Feeds</label>
              <div class="checks">{"".join(feed_checks)}</div>
            </div>

            <hr style="border:0;border-top:1px solid var(--border);margin:4px 0;">
            <div>
              <h3 style="margin:0 0 4px 0;font-size:16px;">v5 Automation, Staff Ops &amp; Community Settings</h3>
              <div class="muted" style="font-size:12.5px;">Configure community suggestions, weekly shift digests, infraction strike escalation, and ER:LC automation using your server's channels and roles.</div>
            </div>

            <div class="form-grid">
              <div class="field">
                <label for="cfg-suggestions-channel">Community Suggestions Channel</label>
                <select class="input" id="cfg-suggestions-channel" name="suggestions_channel_id">
                  {suggestions_ch_opts}
                </select>
              </div>
              <div class="field">
                <label for="cfg-escalation-threshold">Infraction Strike Escalation Threshold (0 = disabled)</label>
                <input class="input" id="cfg-escalation-threshold" type="number" min="0" max="100" name="infraction_escalation_threshold" value="{config.infraction_escalation_threshold}">
              </div>
              <div class="field">
                <label for="cfg-escalation-channel">Infraction Strike Escalation Channel</label>
                <select class="input" id="cfg-escalation-channel" name="infraction_escalation_channel_id">
                  {escalation_ch_opts}
                </select>
              </div>
            </div>

            <div class="field">
              <label>Weekly Quota Digest</label>
              <div class="checks" style="margin-bottom:8px;">
                <label><input type="checkbox" name="quota_digest_enabled" value="1" {quota_digest_checked}> Enable automatic weekly shift quota digest</label>
              </div>
              <div class="form-grid">
                <div class="field">
                  <label for="cfg-quota-channel">Digest Channel</label>
                  <select class="input" id="cfg-quota-channel" name="quota_digest_channel_id">
                    {quota_ch_opts}
                  </select>
                </div>
                <div class="field">
                  <label for="cfg-quota-weekday">Digest Day</label>
                  <select class="input" id="cfg-quota-weekday" name="quota_digest_weekday">
                    {weekday_opts}
                  </select>
                </div>
                <div class="field">
                  <label for="cfg-quota-hour">Digest Time <span data-local-tz-label="1">(Local)</span></label>
                  <select class="input" id="cfg-quota-hour" name="quota_digest_hour_utc" data-local-utc-hours="1">
                    {hour_opts}
                  </select>
                </div>
              </div>
            </div>

            <div class="field">
              <label>ER:LC In-Game Welcome PM (On Join)</label>
              <div class="checks" style="margin-bottom:8px;">
                <label><input type="checkbox" name="auto_join_pm_enabled" value="1" {auto_join_pm_checked}> Send an automatic in-game Private Message (<code>:pm</code>) when a player joins your ER:LC server</label>
              </div>
              <div class="field">
                <label for="cfg-auto-join-pm-msg">Welcome PM Message (placeholders: <code>{{server}}</code>, <code>{{code}}</code>, <code>{{player}}</code>)</label>
                <textarea class="input" id="cfg-auto-join-pm-msg" rows="3" maxlength="400" name="auto_join_pm_message" placeholder="{html.escape(DEFAULT_AUTO_JOIN_PM_MESSAGE)}">{html.escape(auto_join_pm_text)}</textarea>
              </div>
            </div>

            <div class="field">
              <label>ER:LC Rotating Auto-Hints &amp; Messages (:h / :m)</label>
              <div class="checks" style="margin-bottom:8px;">
                <label><input type="checkbox" name="auto_hint_enabled" value="1" {auto_hint_checked}> Enable rotating in-game <code>:h</code> hints and <code>:m</code> announcements while server is active</label>
              </div>
              <div class="form-grid">
                <div class="field">
                  <label for="cfg-auto-hint-mode">Default Delivery Mode (when a line has no :h / :m prefix)</label>
                  <select class="input" id="cfg-auto-hint-mode" name="auto_hint_mode">
                    <option value="hint" {auto_hint_mode_hint_sel}>Hint (:h)</option>
                    <option value="message" {auto_hint_mode_msg_sel}>Announcement (:m)</option>
                  </select>
                </div>
                <div class="field">
                  <label for="cfg-auto-hint-interval">Interval (Minutes, 1-1440)</label>
                  <input class="input" id="cfg-auto-hint-interval" type="number" min="1" max="1440" name="auto_hint_interval_minutes" value="{config.auto_hint_interval_minutes}">
                </div>
                <div class="field" style="grid-column:1 / -1;">
                  <label for="cfg-auto-hint-messages">Rotating Messages (one per line, max 25 — prefix lines with <code>:m </code> or <code>:h </code>, supports <code>{{server}}</code> &amp; <code>{{code}}</code>)</label>
                  <textarea class="input" id="cfg-auto-hint-messages" rows="5" name="auto_hint_messages" placeholder="{html.escape(auto_hint_placeholder)}">{html.escape(auto_hint_messages_text)}</textarea>
                </div>
              </div>
            </div>

            <div class="field">
              <label>ER:LC Staff-Ratio Alerts</label>
              <div class="checks" style="margin-bottom:8px;">
                <label><input type="checkbox" name="staff_ratio_alert_enabled" value="1" {staff_ratio_checked}> Enable low staff-to-player ratio alerts</label>
              </div>
              <div class="form-grid">
                <div class="field">
                  <label for="cfg-ratio-channel">Alert Channel</label>
                  <select class="input" id="cfg-ratio-channel" name="staff_ratio_alert_channel_id">
                    {ratio_ch_opts}
                  </select>
                </div>
                <div class="field">
                  <label for="cfg-ratio-role">Alert Ping Role</label>
                  <select class="input" id="cfg-ratio-role" name="staff_ratio_alert_role_id">
                    {ratio_role_opts}
                  </select>
                </div>
                <div class="field">
                  <label for="cfg-ratio-min-players">Min Players Online (1-100)</label>
                  <input class="input" id="cfg-ratio-min-players" type="number" min="1" max="100" name="staff_ratio_min_players" value="{config.staff_ratio_min_players}">
                </div>
                <div class="field">
                  <label for="cfg-ratio-min-staff">Min Staff Required (1-50)</label>
                  <input class="input" id="cfg-ratio-min-staff" type="number" min="1" max="50" name="staff_ratio_min_staff" value="{config.staff_ratio_min_staff}">
                </div>
                <div class="field">
                  <label for="cfg-ratio-cooldown">Alert Cooldown (Minutes, 1-1440)</label>
                  <input class="input" id="cfg-ratio-cooldown" type="number" min="1" max="1440" name="staff_ratio_cooldown_minutes" value="{config.staff_ratio_cooldown_minutes}">
                </div>
              </div>
            </div>

            <div>
              <button class="btn btn-primary" type="submit">Save Server Settings</button>
            </div>
          </form>
        </div>
        """

    async def handle_guild_dashboard(self, request: web.Request) -> web.StreamResponse:
        session = await self._get_session_async(request)
        if session is None:
            raise web.HTTPFound("/")

        try:
            guild_id = int(request.match_info["guild_id"])
        except ValueError:
            raise web.HTTPNotFound(text="Server not found.")

        oauth_guild = next(
            (g for g in session.guilds if str(g.get("id")) == str(guild_id)),
            None,
        )
        guild = self.bot.get_guild(guild_id)
        owner_override = is_bot_owner(session.user_id, self.bot)
        if guild is None or (oauth_guild is None and not owner_override):
            body = '<div class="alert">Server not found, or you do not have access to it.</div><a class="btn btn-ghost" href="/dashboard">← Back to Servers</a>'
            return web.Response(
                status=404,
                text=_layout_page(
                    title="Server Not Found",
                    body_html=body,
                    session=session,
                    is_owner=self._is_owner_session(session),
                ),
                content_type="text/html",
            )

        license_gate = getattr(self.bot, "license", None)
        if license_gate is not None:
            decision = license_gate.check_guild_access(guild_id, feature="dashboard")
            if not decision.allowed:
                body = (
                    f'<div class="alert">{html.escape(decision.reason)}</div>'
                    '<a class="btn btn-ghost" href="/dashboard">← Back to Servers</a>'
                )
                return web.Response(
                    status=403,
                    text=_layout_page(
                        title="Dashboard Disabled",
                        body_html=body,
                        session=session,
                        is_owner=self._is_owner_session(session),
                    ),
                    content_type="text/html",
                )

        config = self.bot.config_store.get(guild.id)
        guild_categories = get_guild_ticket_categories(config)
        is_admin, is_staff, allowed_cats = await self._allowed_categories_for_user_async(
            guild, session.user_id, oauth_guild
        )
        cat_filter = request.query.get("cat", "all").strip()
        if cat_filter not in {"all", *guild_categories.keys()}:
            cat_filter = "all"
        search_q = request.query.get("q", "").strip()
        try:
            page = max(1, int(request.query.get("page", "1")))
        except ValueError:
            page = 1

        open_tickets = self._collect_open_tickets(
            guild,
            user_id=session.user_id,
            allowed_categories=allowed_cats,
            category_filter=cat_filter,
        )

        visible_transcripts, total_transcripts = await self.bot.transcript_store.list_for_guild_async(
            guild.id,
            owner_id=None if is_staff else session.user_id,
            allowed_categories=allowed_cats,
            viewer_user_id=session.user_id,
            category_filter=cat_filter,
            search_query=search_q or None,
            page=page,
            per_page=TRANSCRIPTS_PER_PAGE,
        )
        total_pages = max(1, (total_transcripts + TRANSCRIPTS_PER_PAGE - 1) // TRANSCRIPTS_PER_PAGE)

        open_cards: list[str] = []
        for t in open_tickets:
            open_cards.append(
                f"""
                <div class="card ticket-item" data-cat="{html.escape(t['category_key'])}">
                  <div class="card-top" style="justify-content:space-between;">
                    <div class="card-title">#{html.escape(t['channel_name'])}</div>
                    <span class="pill pill-open">Open</span>
                  </div>
                  <div class="pills">
                    <span class="pill pill-accent">{html.escape(t['category_emoji'])} {html.escape(t['category_label'])}</span>
                  </div>
                  <div class="muted" style="font-size:13px;">
                    Opened by <strong style="color:var(--text);">{html.escape(t['owner_name'])}</strong><br>
                    {html.escape(t['created_display'])}
                  </div>
                  <a class="btn btn-ghost" href="{html.escape(t['jump_url'])}" target="_blank" rel="noopener noreferrer">Open in Discord ↗</a>
                </div>
                """
            )

        open_html = (
            f'<div class="grid" id="open-tickets-grid">{"".join(open_cards)}</div>'
            if open_cards
            else '<div class="empty">No open tickets match this filter.</div>'
        )

        transcript_rows: list[str] = []
        for tr in visible_transcripts:
            reason_preview = (
                f'<div class="muted" style="font-size:12px;margin-top:2px;">{html.escape(tr.close_reason[:60])}</div>'
                if tr.close_reason
                else ""
            )
            transcript_rows.append(
                f"""
                <tr class="ticket-item" data-cat="{html.escape(tr.category_key)}">
                  <td><strong>#{html.escape(tr.channel_name)}</strong>{reason_preview}</td>
                  <td><span class="pill pill-accent">{html.escape(tr.category_emoji)} {html.escape(tr.category_label)}</span></td>
                  <td>{html.escape(tr.owner_name)}</td>
                  <td>{html.escape(tr.closed_by_name)}</td>
                  <td>{tr.message_count}</td>
                  <td class="muted"><time data-ts="{html.escape(tr.closed_at)}" data-fmt="datetime">{html.escape(_format_iso_display(tr.closed_at))}</time></td>
                  <td><a class="btn btn-accent" style="padding:6px 12px;font-size:13px;" href="/transcript/{html.escape(tr.transcript_id)}">View Transcript →</a></td>
                </tr>
                """
            )

        default_tab = "overview" if is_staff else "tickets"

        def _page_url(
            target_page: int,
            target_cat: str | None = None,
            target_tab: str | None = None,
        ) -> str:
            params: dict[str, str] = {}
            t = target_tab if target_tab is not None else active_tab
            if t and t != default_tab:
                params["tab"] = t
            c = target_cat if target_cat is not None else cat_filter
            if c != "all":
                params["cat"] = c
            if search_q:
                params["q"] = search_q
            if target_page > 1:
                params["page"] = str(target_page)
            qs = urlencode(params)
            return f"/dashboard/{guild.id}" + (f"?{qs}" if qs else "")

        valid_tabs = {"tickets", "stats", "transcripts"}
        if is_staff:
            valid_tabs.update({"overview", "notifications"})
        if is_admin:
            valid_tabs.add("settings")
        raw_tab = request.query.get("tab", "").strip().lower()
        if raw_tab in valid_tabs:
            active_tab = raw_tab
        elif is_admin and (request.query.get("saved") == "1" or request.query.get("error")):
            active_tab = "settings"
        elif search_q or page > 1:
            active_tab = "transcripts"
        elif "cat" in request.query:
            active_tab = "tickets"
        else:
            active_tab = default_tab

        pagination_html = ""
        if total_pages > 1:
            prev_link = (
                f'<a class="btn btn-ghost btn-sm" href="{html.escape(_page_url(page - 1, target_tab="transcripts"))}">← Previous</a>'
                if page > 1
                else '<span class="muted">← Previous</span>'
            )
            next_link = (
                f'<a class="btn btn-ghost btn-sm" href="{html.escape(_page_url(page + 1, target_tab="transcripts"))}">Next →</a>'
                if page < total_pages
                else '<span class="muted">Next →</span>'
            )
            pagination_html = f"""
            <div class="pagination">
              {prev_link}
              <span class="muted" style="font-size:13px;">Page {page} of {total_pages} ({total_transcripts} total)</span>
              {next_link}
            </div>
            """

        transcripts_html = (
            f"""
            <div class="table-wrap">
              <table>
                <thead>
                  <tr>
                    <th>Channel</th>
                    <th>Category</th>
                    <th>Opened By</th>
                    <th>Closed By</th>
                    <th>Messages</th>
                    <th>Closed At</th>
                    <th></th>
                  </tr>
                </thead>
                <tbody>{"".join(transcript_rows)}</tbody>
              </table>
            </div>
            {pagination_html}
            """
            if transcript_rows
            else '<div class="empty">No closed ticket transcripts match your filter.</div>'
        )

        icon_url = (
            _discord_guild_icon_url(guild.id, oauth_guild.get("icon"))
            if oauth_guild is not None
            else (str(guild.icon.url) if guild.icon is not None else None)
        )
        icon_html = (
            f'<img class="guild-img" src="{html.escape(icon_url)}" alt="">'
            if icon_url
            else f'<div class="guild-fallback">{html.escape(guild.name[:2].upper())}</div>'
        )
        scope_note = (
            "Administrator access"
            if is_admin
            else ("Staff access" if is_staff else "Member access")
        )

        flash_banner = ""
        if request.query.get("saved") == "1":
            flash_banner = '<div class="alert alert-ok">Server configuration saved and live status panel refreshed.</div>'
        elif request.query.get("error"):
            flash_banner = f'<div class="alert">{html.escape(request.query["error"])}</div>'

        status_section = await self._render_live_status_section(config) if is_staff else ""
        server_stats_html = await self._render_server_stats_panel(guild, config)
        if is_staff:
            server_stats_html += await self._render_staff_ops_summary(guild)
        config_section = (
            self._render_config_editor(guild, config, session.csrf_token)
            if is_admin
            else ""
        )

        filter_links = [("all", "All")] + [
            (cat.key, f"{html.escape(cat.emoji)} {html.escape(cat.label)}")
            for cat in guild_categories.values()
        ]
        ticket_filter_html = "".join(
            f'<a class="filter-btn{" active" if cat_filter == k else ""}" href="{html.escape(_page_url(1, k, "tickets"))}">{lbl}</a>'
            for k, lbl in filter_links
        )
        transcript_filter_html = "".join(
            f'<a class="filter-btn{" active" if cat_filter == k else ""}" href="{html.escape(_page_url(1, k, "transcripts"))}">{lbl}</a>'
            for k, lbl in filter_links
        )

        setup_wizard_btn = (
            f'<a class="btn btn-primary btn-sm" href="/setup/{guild.id}" style="width:100%;">Open Setup Wizard ↗</a>'
            if is_admin
            else ""
        )
        overview_tab_btn = (
            f'<a class="dash-tab{" active" if active_tab == "overview" else ""}" href="{html.escape(_page_url(1, target_tab="overview"))}" data-tab-target="overview" role="tab" aria-selected="{"true" if active_tab == "overview" else "false"}">'
            '<span class="dash-tab-left"><span>Overview</span></span></a>'
            if is_staff
            else ""
        )
        settings_tab_btn = (
            f'<a class="dash-tab{" active" if active_tab == "settings" else ""}" href="{html.escape(_page_url(1, target_tab="settings"))}" data-tab-target="settings" role="tab" aria-selected="{"true" if active_tab == "settings" else "false"}">'
            '<span class="dash-tab-left"><span>Settings</span></span></a>'
            if is_admin
            else ""
        )
        settings_panel_html = (
            f'<section class="tab-panel" data-tab-panel="settings"{" hidden" if active_tab != "settings" else ""}>{config_section}</section>'
            if is_admin
            else ""
        )
        overview_settings_cta = (
            '<a class="btn btn-ghost btn-sm" href="?tab=settings" data-open-tab="settings">Edit Settings →</a>'
            if is_admin
            else ""
        )
        overview_setup_cta = (
            f'<a class="btn btn-primary btn-sm" href="/setup/{guild.id}">Launch Web Setup ↗</a>'
            if is_admin
            else ""
        )
        overview_panel_html = (
            f"""
            <section class="tab-panel" data-tab-panel="overview"{" hidden" if active_tab != "overview" else ""}>
              <div class="ov-stack">
                <div class="card ov-hero">
                  <div class="ov-hero-row">
                    <div class="ov-hero-id">
                      {icon_html}
                      <div style="min-width:0;">
                        <h1 class="ov-hero-title">{html.escape(guild.name)}</h1>
                        <div class="ov-hero-meta">
                          <span class="pill pill-accent">{html.escape(scope_note)}</span>
                        </div>
                      </div>
                    </div>
                    <div class="ov-hero-actions">
                      {overview_setup_cta}
                      {overview_settings_cta}
                    </div>
                  </div>
                </div>

                {status_section}

                <div class="ov-actions-grid">
                  <div class="card card-clickable ov-action-card">
                    <div style="display:flex;flex-direction:column;gap:8px;">
                      <div class="ov-action-top">
                        <div class="card-title">Open Tickets</div>
                        <span class="pill {"pill-open" if len(open_tickets) > 0 else ""}">{len(open_tickets)} open</span>
                      </div>
                      <div class="muted" style="font-size:13px;line-height:1.5;">Inspect active support channels and jump straight into Discord.</div>
                    </div>
                    <div><a class="btn btn-accent btn-sm" href="{html.escape(_page_url(1, target_tab="tickets"))}" data-open-tab="tickets">View Open Tickets →</a></div>
                  </div>
                  <div class="card card-clickable ov-action-card">
                    <div style="display:flex;flex-direction:column;gap:8px;">
                      <div class="ov-action-top">
                        <div class="card-title">Ticket Transcripts</div>
                        <span class="pill pill-accent">{total_transcripts} archived</span>
                      </div>
                      <div class="muted" style="font-size:13px;line-height:1.5;">Search, filter, and review archived ticket logs with attachments.</div>
                    </div>
                    <div><a class="btn btn-accent btn-sm" href="{html.escape(_page_url(1, target_tab="transcripts"))}" data-open-tab="transcripts">Browse Transcripts →</a></div>
                  </div>
                  <div class="card card-clickable ov-action-card">
                    <div style="display:flex;flex-direction:column;gap:8px;">
                      <div class="ov-action-top">
                        <div class="card-title">ER:LC Console</div>
                        <span class="pill pill-accent">Live</span>
                      </div>
                      <div class="muted" style="font-size:13px;line-height:1.5;">View telemetry graphs, 30-day player log history, and run live in-game actions.</div>
                    </div>
                    <div><a class="btn btn-accent btn-sm" href="/dashboard/{guild.id}/erlc">Open ER:LC Console →</a></div>
                  </div>
                  <div class="card card-clickable ov-action-card">
                    <div style="display:flex;flex-direction:column;gap:8px;">
                      <div class="ov-action-top">
                        <div class="card-title">Applications</div>
                        <span class="pill pill-accent">Staff Ops</span>
                      </div>
                      <div class="muted" style="font-size:13px;line-height:1.5;">Manage custom staff application forms, review submissions, and share /apply links.</div>
                    </div>
                    <div><a class="btn btn-accent btn-sm" href="/dashboard/{guild.id}/applications">Manage Applications →</a></div>
                  </div>
                </div>
              </div>
            </section>
            """
            if is_staff
            else ""
        )

        notifications_panel_html = (
            f"""
            <section class="tab-panel" data-tab-panel="notifications"{" hidden" if active_tab != "notifications" else ""}>
              <div class="section-head" style="margin-top:0;">
                <h2>Push Notifications</h2>
              </div>
              {render_push_notifications_card(guild.id, session.csrf_token)}
            </section>
            """
            if is_staff
            else ""
        )

        notifications_tab_btn = (
            f'<a class="dash-tab{" active" if active_tab == "notifications" else ""}" href="{html.escape(_page_url(1, target_tab="notifications"))}" data-tab-target="notifications" role="tab" aria-selected="{"true" if active_tab == "notifications" else "false"}">'
            '<span class="dash-tab-left"><span>Push Alerts</span></span></a>'
            if is_staff
            else ""
        )

        tickets_label = "Open Tickets" if is_staff else "My Tickets"
        tickets_filter_bar = (
            f'<div class="filter-row">{ticket_filter_html}</div>'
            if is_staff
            else ""
        )
        transcripts_filter_bar = (
            f'<div class="filter-row" style="margin-bottom:14px;">{transcript_filter_html}</div>'
            if is_staff
            else ""
        )

        erlc_mod_dropdown_html = (
            f"""
            <details class="dash-nav-group">
              <summary>ER:LC &amp; Moderation</summary>
              <div class="dash-nav-group-body">
                <a class="dash-tab" href="/dashboard/{guild.id}/erlc">
                  <span class="dash-tab-left"><span>ER:LC Console</span></span>
                </a>
                <a class="dash-tab" href="/dashboard/{guild.id}/cases">
                  <span class="dash-tab-left"><span>Mod Cases</span></span>
                </a>
                <a class="dash-tab" href="/dashboard/{guild.id}/appeals">
                  <span class="dash-tab-left"><span>Ban Appeals</span></span>
                </a>
              </div>
            </details>
            """
            if is_staff
            else ""
        )

        community_dropdown_html = (
            f"""
            <details class="dash-nav-group">
              <summary>Community &amp; Studio</summary>
              <div class="dash-nav-group-body">
                <a class="dash-tab" href="/dashboard/{guild.id}/applications">
                  <span class="dash-tab-left"><span>Applications</span></span>
                </a>
                <a class="dash-tab" href="/dashboard/{guild.id}/builder">
                  <span class="dash-tab-left"><span>Embed Builder</span></span>
                </a>
                {f'<a class="dash-tab" href="/dashboard/{guild.id}/public-page"><span class="dash-tab-left"><span>Public Server Page</span></span></a>' if is_admin else ''}
              </div>
            </details>
            """
            if is_staff
            else ""
        )

        system_open = " open" if active_tab in {"notifications", "settings"} else ""
        system_dropdown_html = (
            f"""
            <details class="dash-nav-group"{system_open}>
              <summary>Alerts &amp; Settings</summary>
              <div class="dash-nav-group-body">
                {notifications_tab_btn}
                <a class="dash-tab" href="/dashboard/{guild.id}/audit">
                  <span class="dash-tab-left"><span>Audit Log</span></span>
                </a>
                {settings_tab_btn}
              </div>
            </details>
            """
            if is_staff
            else ""
        )

        body = f"""
        <div class="dash-shell">
          <aside class="dash-sidebar" aria-label="Server navigation">
            <div class="dash-guild-card">
              <a class="meta-pill" href="/dashboard" style="align-self:flex-start;">← All Servers</a>
              <div class="card-top">
                {icon_html}
                <div style="min-width:0;">
                  <div class="dash-guild-name">{html.escape(guild.name)}</div>
                  <div class="dash-guild-role">{html.escape(scope_note)}</div>
                </div>
              </div>
              {setup_wizard_btn}
            </div>

            <details class="dash-mobile-drawer" open>
              <summary class="dash-mobile-summary">Navigation — {html.escape(guild.name)}</summary>
              <nav class="dash-nav-stack" data-dash-tabs="1" role="tablist" aria-label="Dashboard sections">
                <details class="dash-nav-group" open>
                  <summary>Workspace</summary>
                  <div class="dash-nav-group-body">
                    {overview_tab_btn}
                    <a class="dash-tab{" active" if active_tab == "tickets" else ""}" href="{html.escape(_page_url(1, target_tab="tickets"))}" data-tab-target="tickets" role="tab" aria-selected="{"true" if active_tab == "tickets" else "false"}">
                      <span class="dash-tab-left"><span>{tickets_label}</span></span>
                      <span class="dash-tab-badge">{len(open_tickets)}</span>
                    </a>
                    <a class="dash-tab{" active" if active_tab == "stats" else ""}" href="{html.escape(_page_url(1, target_tab="stats"))}" data-tab-target="stats" role="tab" aria-selected="{"true" if active_tab == "stats" else "false"}">
                      <span class="dash-tab-left"><span>Server Stats</span></span>
                    </a>
                    <a class="dash-tab{" active" if active_tab == "transcripts" else ""}" href="{html.escape(_page_url(1, target_tab="transcripts"))}" data-tab-target="transcripts" role="tab" aria-selected="{"true" if active_tab == "transcripts" else "false"}">
                      <span class="dash-tab-left"><span>Transcripts</span></span>
                      <span class="dash-tab-badge">{total_transcripts}</span>
                    </a>
                  </div>
                </details>
                {erlc_mod_dropdown_html}
                {community_dropdown_html}
                {system_dropdown_html}
              </nav>
            </details>
          </aside>

          <div class="dash-main">
            {flash_banner}
            {overview_panel_html}

            <section class="tab-panel" data-tab-panel="tickets"{" hidden" if active_tab != "tickets" else ""}>
              <div class="section-head" style="margin-top:0;">
                <h2>{tickets_label} ({len(open_tickets)})</h2>
                {tickets_filter_bar}
              </div>
              {open_html}
            </section>

            <section class="tab-panel" data-tab-panel="stats"{" hidden" if active_tab != "stats" else ""}>
              {server_stats_html}
            </section>

            <section class="tab-panel" data-tab-panel="transcripts"{" hidden" if active_tab != "transcripts" else ""}>
              <div class="section-head" style="margin-top:0;">
                <h2>Closed Ticket Transcripts ({total_transcripts})</h2>
                <form class="search-bar" method="get" action="/dashboard/{guild.id}">
                  <input type="hidden" name="tab" value="transcripts">
                  {'<input type="hidden" name="cat" value="' + html.escape(cat_filter) + '">' if cat_filter != 'all' else ''}
                  <input class="input" type="search" name="q" value="{html.escape(search_q)}" placeholder="Search transcripts, users, messages...">
                  <button class="btn btn-ghost btn-sm" type="submit">Search</button>
                </form>
              </div>
              {transcripts_filter_bar}
              {transcripts_html}
            </section>

            {notifications_panel_html}
            {settings_panel_html}
          </div>
        </div>
        """
        return web.Response(
            text=_layout_page(
                title=f"{guild.name} — Dashboard",
                body_html=body,
                session=session,
                is_owner=self._is_owner_session(session),
            ),
            content_type="text/html",
        )

    async def handle_update_settings(self, request: web.Request) -> web.StreamResponse:
        session = await self._get_session_async(request)
        if session is None:
            raise web.HTTPFound("/")

        try:
            guild_id = int(request.match_info["guild_id"])
        except ValueError:
            raise web.HTTPNotFound(text="Server not found.")

        oauth_guild = next(
            (g for g in session.guilds if str(g.get("id")) == str(guild_id)),
            None,
        )
        guild = self.bot.get_guild(guild_id)
        if oauth_guild is None or guild is None:
            raise web.HTTPNotFound(text="Server not found.")

        license_gate = getattr(self.bot, "license", None)
        if license_gate is not None:
            decision = license_gate.check_guild_access(guild_id, feature="dashboard")
            if not decision.allowed:
                raise web.HTTPForbidden(text=decision.reason)

        is_admin, _, _ = await self._allowed_categories_for_user_async(
            guild, session.user_id, oauth_guild
        )
        if not is_admin:
            raise web.HTTPForbidden(text="Manage Server permission is required to edit settings.")

        form = await request.post()
        submitted_csrf = str(form.get("csrf_token", "")).strip()
        if not submitted_csrf or not hmac.compare_digest(submitted_csrf, session.csrf_token):
            raise web.HTTPForbidden(text="Invalid CSRF token.")

        config = self.bot.config_store.get(guild.id)
        if config is None:
            raise web.HTTPFound(f"/dashboard/{guild.id}?error={quote('Run /setup in Discord first.')}")

        raw_threshold = str(form.get("vote_threshold", config.vote_threshold)).strip()
        try:
            threshold = int(raw_threshold)
            if not 1 <= threshold <= 100:
                raise ValueError
        except ValueError:
            raise web.HTTPFound(
                f"/dashboard/{guild.id}?error={quote('Vote threshold must be between 1 and 100.')}"
            )

        url_fields = (
            ("status_banner_url", "Status Banner URL"),
            ("vote_banner_url", "Session Vote Banner URL"),
            ("session_banner_url", "Startup Banner URL"),
            ("shutdown_banner_url", "Shutdown Banner URL"),
            ("reminder_banner_url", "Session Reminder Banner URL"),
            ("ticket_banner_url", "Ticket Banner URL"),
            ("ticket_logo_url", "Ticket Bottom Logo URL"),
        )
        parsed_urls: dict[str, str | None] = {}
        for attr, label in url_fields:
            raw_url = str(form.get(attr, "")).strip() or None
            if raw_url is not None and not is_valid_http_url(raw_url):
                raise web.HTTPFound(
                    f"/dashboard/{guild.id}?error={quote(f'{label} must be a valid http(s) URL.')}"
                )
            parsed_urls[attr] = raw_url

        config.vote_threshold = threshold
        if "shift_quota_minutes" in form:
            raw_quota = str(form.get("shift_quota_minutes", "")).strip()
            if raw_quota:
                try:
                    q_val = int(raw_quota)
                    if 0 <= q_val <= 10080:
                        config.shift_quota_minutes = q_val
                except ValueError:
                    pass
        if "ticket_auto_close_hours" in form:
            raw_ac = str(form.get("ticket_auto_close_hours", "")).strip()
            if not raw_ac or raw_ac == "0":
                config.ticket_auto_close_hours = None
            else:
                try:
                    ac_val = int(raw_ac)
                    if 1 <= ac_val <= 720:
                        config.ticket_auto_close_hours = ac_val
                except ValueError:
                    pass

        for attr, val in parsed_urls.items():
            setattr(config, attr, val)

        config.schedule_text = str(form.get("schedule_text", "")).strip()[:500] or None
        config.status_footer_text = str(form.get("status_footer_text", "")).strip()[:500] or None
        config.ticket_per_category_limit = _parse_checkbox(form, "ticket_per_category_limit")
        config.ticket_require_modal = _parse_checkbox(form, "ticket_require_modal")
        config.ticket_ratings_enabled = _parse_checkbox(form, "ticket_ratings_enabled")

        raw_feeds = form.getall("erlc_log_feeds", []) if hasattr(form, "getall") else []
        config.erlc_log_feeds = [
            str(f) for f in raw_feeds if str(f) in VALID_ERLC_LOG_FEEDS
        ]

        # v5 channel & role dropdown selections (validate positive int or None when blank)
        snowflake_fields: tuple[tuple[str, str], ...] = (
            ("suggestions_channel_id", "Community Suggestions Channel"),
            ("quota_digest_channel_id", "Weekly Quota Digest Channel"),
            ("infraction_escalation_channel_id", "Infraction Escalation Channel"),
            ("staff_ratio_alert_channel_id", "Staff-Ratio Alert Channel"),
            ("staff_ratio_alert_role_id", "Staff-Ratio Alert Role"),
        )
        parsed_snowflakes: dict[str, int | None] = {}
        for attr, label in snowflake_fields:
            if attr in form:
                parsed_id, err = _parse_optional_snowflake(str(form.get(attr, "")), label)
                if err is not None:
                    raise web.HTTPFound(
                        f"/dashboard/{guild.id}?tab=settings&error={quote(err)}"
                    )
                parsed_snowflakes[attr] = parsed_id

        # Validate v5 numeric & enum fields before mutating config
        parsed_ints: dict[str, int] = {}
        int_specs: tuple[tuple[str, str, int, int, int | None], ...] = (
            ("quota_digest_weekday", "Quota Digest Day", 0, 6, None),
            ("quota_digest_hour_utc", "Quota Digest Time (UTC)", 0, 23, None),
            ("infraction_escalation_threshold", "Infraction Escalation Threshold", 0, 100, 0),
            ("auto_hint_interval_minutes", "Auto-Hint Interval", 1, 1440, None),
            ("staff_ratio_min_players", "Staff-Ratio Min Players", 1, 100, None),
            ("staff_ratio_min_staff", "Staff-Ratio Min Staff", 1, 50, None),
            ("staff_ratio_cooldown_minutes", "Staff-Ratio Alert Cooldown", 1, 1440, None),
        )
        for attr, label, lo, hi, blank_default in int_specs:
            if attr in form:
                raw_num = str(form.get(attr, "")).strip()
                if not raw_num and blank_default is not None:
                    parsed_ints[attr] = blank_default
                    continue
                try:
                    num = int(raw_num)
                    if not lo <= num <= hi:
                        raise ValueError
                except ValueError:
                    raise web.HTTPFound(
                        f"/dashboard/{guild.id}?tab=settings&error={quote(f'{label} must be between {lo} and {hi}.')}"
                    )
                parsed_ints[attr] = num

        parsed_hint_mode: str | None = None
        if "auto_hint_mode" in form:
            raw_mode = str(form.get("auto_hint_mode", "")).strip().lower()
            if raw_mode not in {"hint", "message"}:
                raise web.HTTPFound(
                    f"/dashboard/{guild.id}?tab=settings&error={quote('Auto-Hint delivery mode must be hint or message.')}"
                )
            parsed_hint_mode = raw_mode

        for attr, snowflake_val in parsed_snowflakes.items():
            setattr(config, attr, snowflake_val)
        for attr, int_val in parsed_ints.items():
            setattr(config, attr, int_val)
        if parsed_hint_mode is not None:
            config.auto_hint_mode = parsed_hint_mode

        config.quota_digest_enabled = _parse_checkbox(form, "quota_digest_enabled")
        config.auto_join_pm_enabled = _parse_checkbox(form, "auto_join_pm_enabled")
        if "auto_join_pm_message" in form:
            raw_pm = " ".join(str(form.get("auto_join_pm_message", "")).split())[:400]
            config.auto_join_pm_message = raw_pm or None
        config.auto_hint_enabled = _parse_checkbox(form, "auto_hint_enabled")
        config.staff_ratio_alert_enabled = _parse_checkbox(form, "staff_ratio_alert_enabled")

        if "auto_hint_messages" in form:
            raw_msgs = str(form.get("auto_hint_messages", ""))
            cleaned_msgs: list[str] = []
            for line in raw_msgs.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
                stripped = " ".join(line.split()).strip()[:200]
                if stripped:
                    cleaned_msgs.append(stripped)
                if len(cleaned_msgs) >= 25:
                    break
            config.auto_hint_messages = cleaned_msgs

        await self.bot.config_store.save_async(guild.id)
        from erlc_bot.audit_log import record_audit_event

        await record_audit_event(
            self.bot,
            guild.id,
            category="settings",
            action="settings.update",
            actor_id=session.user_id,
            actor_name=session.global_name,
            source="web",
            summary="Updated server configuration via Web Dashboard Settings",
        )
        try:
            await self.bot.refresh_guild_embeds(guild.id, config)
        except Exception:
            logger.debug("Could not refresh embeds after dashboard update", exc_info=True)

        raise web.HTTPFound(f"/dashboard/{guild.id}?tab=settings&saved=1")

    async def _authorize_transcript_access(
        self,
        request: web.Request,
        transcript_id: str,
        guild_id: int,
        owner_id: int,
        category_key: str,
    ) -> tuple[bool, bool, str]:
        """Return ``(allowed, needs_login, share_query)``."""
        share_token = request.query.get("share")
        if self._verify_transcript_share(transcript_id, share_token):
            return True, False, f"?share={quote(share_token or '')}"

        session = await self._get_session_async(request)
        if session is None:
            return False, True, ""

        if session.user_id == owner_id or is_bot_owner(session.user_id, self.bot):
            return True, False, ""

        oauth_guild = next(
            (g for g in session.guilds if str(g.get("id")) == str(guild_id)),
            None,
        )
        guild = self.bot.get_guild(guild_id)
        if oauth_guild is None or guild is None:
            return False, False, ""

        _, is_staff, allowed_cats = await self._allowed_categories_for_user_async(
            guild, session.user_id, oauth_guild
        )
        if not is_staff:
            return False, False, ""
        if allowed_cats is None or category_key in allowed_cats:
            return True, False, ""
        return False, False, ""

    async def handle_transcript(self, request: web.Request) -> web.StreamResponse:
        transcript_id = request.match_info["transcript_id"]
        transcript = await self.bot.transcript_store.get_async(transcript_id)
        if transcript is None:
            body = '<div class="alert">Transcript not found or link is invalid.</div><a class="btn btn-ghost" href="/">Go to Dashboard</a>'
            return web.Response(
                status=404,
                text=_layout_page(title="Transcript Not Found", body_html=body),
                content_type="text/html",
                headers={"X-Robots-Tag": "noindex, nofollow"},
            )

        allowed, needs_login, share_query = await self._authorize_transcript_access(
            request,
            transcript_id,
            transcript.guild_id,
            transcript.owner_id,
            transcript.category_key,
        )
        if needs_login:
            next_url = quote(f"/transcript/{transcript_id}", safe="")
            raise web.HTTPFound(f"/auth/login?next={next_url}")
        if not allowed:
            session = await self._get_session_async(request)
            body = '<div class="alert">You do not have permission to view this ticket transcript.</div><a class="btn btn-ghost" href="/dashboard">← Back to Servers</a>'
            return web.Response(
                status=403,
                text=_layout_page(title="Access Denied", body_html=body, session=session),
                content_type="text/html",
                headers={"X-Robots-Tag": "noindex, nofollow"},
            )

        return web.Response(
            text=render_transcript_html(transcript, share_query=share_query),
            content_type="text/html",
            headers={"X-Robots-Tag": "noindex, nofollow"},
        )

    async def handle_transcript_asset(self, request: web.Request) -> web.StreamResponse:
        transcript_id = request.match_info["transcript_id"]
        asset_name = request.match_info["asset_name"]

        transcript = await self.bot.transcript_store.get_async(transcript_id)
        if transcript is None:
            raise web.HTTPNotFound(text="Transcript not found.")

        allowed, needs_login, _ = await self._authorize_transcript_access(
            request,
            transcript_id,
            transcript.guild_id,
            transcript.owner_id,
            transcript.category_key,
        )
        if needs_login:
            raise web.HTTPUnauthorized(text="Sign in to access transcript attachments.")
        if not allowed:
            raise web.HTTPForbidden(text="Access denied.")

        asset_path = self.bot.transcript_store.get_asset_path(transcript_id, asset_name)
        if asset_path is None:
            raise web.HTTPNotFound(text="Attachment not found.")

        content_type, _ = mimetypes.guess_type(asset_path.name)
        resp = web.FileResponse(
            asset_path,
            headers={
                "X-Robots-Tag": "noindex, nofollow",
                "Cache-Control": "private, max-age=86400",
                "Content-Disposition": f'inline; filename="{asset_path.name}"',
            },
        )
        if content_type:
            resp.content_type = content_type
        return resp
