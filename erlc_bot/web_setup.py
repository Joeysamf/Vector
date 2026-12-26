"""Web-based ``/setup`` wizard: page, JSON API, and static assets.

Mounted by :class:`erlc_bot.dashboard.TicketDashboardServer`. All endpoints require a
Discord login (existing OAuth session), a live Manage-Server / Mod-Manager check
against the real guild, and a CSRF header on every write.
"""

from __future__ import annotations

import hmac
import html
import json
import logging
import os
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import discord
from aiohttp import web

from erlc_bot.config import (
    ALL_SETUP_FEATURES,
    DEFAULT_AUTO_HINT_MESSAGES,
    DEFAULT_AUTO_JOIN_PM_MESSAGE,
    get_global_erlc_authorization,
)
from erlc_bot.permissions import is_mod_manager
from erlc_bot.setup_apply import apply_setup_payload, config_to_web
from erlc_bot.transcripts import get_dashboard_base_url
from erlc_bot.uploads import ALLOWED_UPLOAD_SLOTS, DEFAULT_UPLOADS_DIR, validate_and_save_upload
from erlc_bot.utils import is_bot_owner

if TYPE_CHECKING:
    from erlc_bot.dashboard import DashboardSession, TicketDashboardServer
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent / "web" / "setup"
BANNER_ASSETS_DIR = Path(__file__).resolve().parent / "assets" / "banners"
BANNER_BACKGROUNDS: tuple[dict[str, str], ...] = (
    {"id": "banner_bg_1", "file": "banner_bg_1.png", "label": "City Park"},
    {"id": "banner_bg_2", "file": "banner_bg_2.png", "label": "Night Highway"},
    {"id": "banner_bg_3", "file": "banner_bg_3.png", "label": "Royal Scoops"},
    {"id": "banner_bg_4", "file": "banner_bg_4.png", "label": "Bayside Pier"},
)
_BANNER_BACKGROUND_FILES: dict[str, str] = {
    item["file"]: "image/png" for item in BANNER_BACKGROUNDS
}
STATIC_FILES: dict[str, str] = {
    "setup.css": "text/css; charset=utf-8",
    "setup.js": "application/javascript; charset=utf-8",
}
MAX_BODY_BYTES = 256 * 1024
MAX_UPLOAD_BYTES = 9 * 1024 * 1024
WRITE_LIMIT = 30  # writes per minute per user
_CHANNEL_KINDS: dict[discord.ChannelType, str] = {
    discord.ChannelType.text: "text",
    discord.ChannelType.news: "news",
    discord.ChannelType.voice: "voice",
    discord.ChannelType.stage_voice: "stage",
    discord.ChannelType.category: "category",
    discord.ChannelType.forum: "forum",
}
_BOT_PERMISSIONS = (
    ("view_channel", "View Channels"),
    ("send_messages", "Send Messages"),
    ("embed_links", "Embed Links"),
    ("add_reactions", "Add Reactions"),
    ("manage_messages", "Manage Messages"),
    ("manage_channels", "Manage Channels"),
    ("manage_roles", "Manage Roles"),
    ("change_nickname", "Change Nickname"),
    ("connect", "Connect (voice)"),
    ("speak", "Speak (voice)"),
)


def web_setup_enabled(bot: ErlcBot) -> bool:
    """True when the website can sign people in (so ``/setup`` may link to it)."""
    if getattr(bot, "dashboard", None) is None:
        return False
    if os.getenv("DASHBOARD_ENABLED", "1").strip() == "0":
        return False
    return bool(os.getenv("DISCORD_CLIENT_SECRET", "").strip())


def build_setup_url(guild_id: int) -> str:
    return f"{get_dashboard_base_url()}/setup/{guild_id}"


def _json_error(status: int, message: str) -> web.HTTPException:
    body = json.dumps({"error": message})
    cls = {
        400: web.HTTPBadRequest,
        401: web.HTTPUnauthorized,
        403: web.HTTPForbidden,
        404: web.HTTPNotFound,
        413: web.HTTPRequestEntityTooLarge,
        429: web.HTTPTooManyRequests,
    }.get(status, web.HTTPBadRequest)
    if cls is web.HTTPRequestEntityTooLarge:
        return cls(max_size=MAX_UPLOAD_BYTES, actual_size=MAX_UPLOAD_BYTES + 1, text=body, content_type="application/json")
    return cls(text=body, content_type="application/json")


class SetupAccess:
    """Resolved, verified context for one request."""

    def __init__(
        self,
        session: DashboardSession,
        guild: discord.Guild,
        member: discord.Member | None,
        privileged: bool,
    ) -> None:
        self.session = session
        self.guild = guild
        self.member = member
        self.privileged = privileged


class WebSetup:
    def __init__(self, server: TicketDashboardServer) -> None:
        self.server = server
        self.bot: ErlcBot = server.bot
        self._writes: dict[int, deque[float]] = defaultdict(deque)

    # ------------------------------------------------------------------ routes
    def register(self, app: web.Application) -> None:
        app.router.add_get("/setup/{guild_id}", self.handle_page)
        app.router.add_get("/static/setup/{name}", self.handle_static)
        app.router.add_get("/static/setup/banners/{name}", self.handle_banner_asset)
        app.router.add_get("/api/setup/{guild_id}/bootstrap", self.handle_bootstrap)
        app.router.add_get("/api/setup/{guild_id}/members", self.handle_members)
        app.router.add_post("/api/setup/{guild_id}/apply", self.handle_apply)
        app.router.add_post("/api/setup/{guild_id}/erlc/test", self.handle_erlc_test)
        app.router.add_post("/api/setup/{guild_id}/upload/{slot}", self.handle_upload)

    # ------------------------------------------------------------------ access
    @staticmethod
    def _guild_id(request: web.Request) -> int:
        try:
            return int(request.match_info["guild_id"])
        except (KeyError, ValueError):
            raise _json_error(404, "Server not found.")

    async def _authorize(
        self, request: web.Request, *, write: bool = False
    ) -> SetupAccess:
        session = await self.server._get_session_async(request)
        if session is None:
            raise _json_error(401, "Please sign in with Discord.")
        guild = self.bot.get_guild(self._guild_id(request))
        if guild is None:
            raise _json_error(404, "I'm not in that server (or it doesn't exist).")

        member, _ = await self.server._resolve_guild_member(guild, session.user_id)
        config = self.bot.config_store.get(guild.id)
        owner_override = is_bot_owner(session.user_id, self.bot)
        if not owner_override and (member is None or not is_mod_manager(member, config, self.bot)):
            raise _json_error(
                403,
                "You need the Manage Server permission or a Mod Manager role in this server.",
            )
        perms = getattr(member, "guild_permissions", None)
        privileged = bool(
            owner_override
            or (perms is not None and (perms.manage_guild or perms.administrator))
        )

        if write:
            submitted = request.headers.get("X-CSRF-Token", "")
            if not submitted or not hmac.compare_digest(submitted, session.csrf_token):
                raise _json_error(403, "Invalid CSRF token. Refresh the page and try again.")
            now = time.time()
            window = self._writes[session.user_id]
            while window and window[0] < now - 60:
                window.popleft()
            if len(window) >= WRITE_LIMIT:
                raise _json_error(429, "Too many requests — slow down for a moment.")
            window.append(now)
        return SetupAccess(session, guild, member, privileged)

    # ------------------------------------------------------------------- pages
    async def handle_page(self, request: web.Request) -> web.StreamResponse:
        from erlc_bot.dashboard import _layout_page

        session = await self.server._get_session_async(request)
        if session is None:
            next_url = quote(request.path, safe="")
            raise web.HTTPFound(f"/auth/login?next={next_url}")
        try:
            await self._authorize(request)
        except web.HTTPException as exc:
            message = json.loads(exc.text or "{}").get("error", "Access denied.")
            body = (
                f'<div class="alert">{html.escape(message)}</div>'
                '<a class="btn btn-ghost" href="/dashboard">← Back to Servers</a>'
            )
            return web.Response(
                status=exc.status,
                text=_layout_page(title="Setup", body_html=body, session=session),
                content_type="text/html",
                headers={"X-Robots-Tag": "noindex, nofollow"},
            )
        try:
            page = (WEB_DIR / "index.html").read_text(encoding="utf-8")
        except OSError:
            raise web.HTTPInternalServerError(text="Setup page assets are missing.")
        return web.Response(
            text=page,
            content_type="text/html",
            headers={"X-Robots-Tag": "noindex, nofollow", "Cache-Control": "no-store"},
        )

    async def handle_static(self, request: web.Request) -> web.StreamResponse:
        name = request.match_info["name"]
        content_type = STATIC_FILES.get(name)
        if content_type is None:
            raise web.HTTPNotFound()
        path = WEB_DIR / name
        if not path.is_file():
            raise web.HTTPNotFound()
        return web.Response(
            body=path.read_bytes(),
            headers={"Content-Type": content_type, "Cache-Control": "no-cache"},
        )

    async def handle_banner_asset(self, request: web.Request) -> web.StreamResponse:
        name = request.match_info["name"]
        content_type = _BANNER_BACKGROUND_FILES.get(name)
        if content_type is None:
            raise web.HTTPNotFound()
        path = BANNER_ASSETS_DIR / name
        if not path.is_file():
            raise web.HTTPNotFound()
        return web.Response(
            body=path.read_bytes(),
            headers={
                "Content-Type": content_type,
                "Cache-Control": "public, max-age=86400",
            },
        )

    # --------------------------------------------------------------- bootstrap
    @staticmethod
    def _channels(guild: discord.Guild) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for ch in guild.channels:
            kind = _CHANNEL_KINDS.get(ch.type)
            if kind is None:
                continue
            parent = getattr(ch, "category", None)
            out.append(
                {
                    "id": str(ch.id),
                    "name": ch.name,
                    "kind": kind,
                    "category": parent.name if parent is not None else None,
                    "position": ch.position,
                }
            )
        return out

    @staticmethod
    def _roles(guild: discord.Guild) -> list[dict[str, Any]]:
        me = getattr(guild, "me", None)
        top = getattr(me, "top_role", None)
        out: list[dict[str, Any]] = []
        for role in guild.roles:
            if role.is_default():
                continue
            out.append(
                {
                    "id": str(role.id),
                    "name": role.name,
                    "color": f"#{role.color.value:06x}" if role.color.value else None,
                    "position": role.position,
                    "managed": role.managed,
                    "assignable": bool(top is not None and role < top and not role.managed),
                }
            )
        out.sort(key=lambda r: -r["position"])
        return out

    @staticmethod
    def _bot_permission_report(guild: discord.Guild) -> list[dict[str, Any]]:
        me = getattr(guild, "me", None)
        perms = getattr(me, "guild_permissions", None)
        if perms is None:
            return []
        return [
            {"name": label, "granted": bool(getattr(perms, attr, False))}
            for attr, label in _BOT_PERMISSIONS
        ]

    async def handle_bootstrap(self, request: web.Request) -> web.StreamResponse:
        from erlc_bot.views import SETUP_FEATURE_META

        access = await self._authorize(request)
        guild = access.guild
        config = self.bot.config_store.get(guild.id)
        bot_user = self.bot.user
        features = [
            {
                "key": key,
                "title": SETUP_FEATURE_META[key][0],
                "icon": SETUP_FEATURE_META[key][1],
                "description": SETUP_FEATURE_META[key][2],
            }
            for key in ALL_SETUP_FEATURES
            if key in SETUP_FEATURE_META
        ]
        users: dict[str, dict[str, Any]] = {}
        if config is not None:
            for uid in dict.fromkeys(
                list(config.mod_user_ids)
                + list(config.admin_user_ids)
                + list(config.mod_manager_user_ids)
            ):
                member = guild.get_member(uid) if hasattr(guild, "get_member") else None
                if member is not None:
                    users[str(uid)] = {
                        "name": member.display_name,
                        "avatar": member.display_avatar.url,
                    }
        session = access.session
        data = {
            "csrf": session.csrf_token,
            "user": {
                "id": str(session.user_id),
                "name": session.global_name or session.username,
                "avatar": session.avatar_url,
            },
            "users": users,
            "guild": {
                "id": str(guild.id),
                "name": guild.name,
                "icon": guild.icon.url if guild.icon else None,
                "member_count": guild.member_count,
            },
            "bot": {
                "name": getattr(bot_user, "display_name", None) or "Vector",
                "avatar": bot_user.display_avatar.url if bot_user else None,
            },
            "privileged": access.privileged,
            "uses_global_authorization": bool(get_global_erlc_authorization()),
            "default_auto_join_pm_message": DEFAULT_AUTO_JOIN_PM_MESSAGE,
            "default_auto_hint_messages": list(DEFAULT_AUTO_HINT_MESSAGES),
            "features": features,
            "upload_slots": list(ALLOWED_UPLOAD_SLOTS),
            "banner_backgrounds": [
                {
                    "id": item["id"],
                    "label": item["label"],
                    "url": f"/static/setup/banners/{item['file']}",
                }
                for item in BANNER_BACKGROUNDS
                if (BANNER_ASSETS_DIR / item["file"]).is_file()
            ],
            "config": config_to_web(config),
            "channels": self._channels(guild),
            "roles": self._roles(guild),
            "bot_permissions": self._bot_permission_report(guild),
            "dashboard_url": f"/dashboard/{guild.id}",
        }
        return web.json_response(data, headers={"Cache-Control": "no-store"})

    async def handle_members(self, request: web.Request) -> web.StreamResponse:
        access = await self._authorize(request)
        query = request.query.get("q", "").strip().lower()[:32]
        if len(query) < 2:
            return web.json_response({"members": []})
        results: list[dict[str, Any]] = []
        for member in access.guild.members:
            if member.bot:
                continue
            if query in member.name.lower() or query in member.display_name.lower():
                results.append(
                    {
                        "id": str(member.id),
                        "name": member.display_name,
                        "username": member.name,
                        "avatar": member.display_avatar.url,
                    }
                )
                if len(results) >= 15:
                    break
        return web.json_response({"members": results})

    # ------------------------------------------------------------------- writes
    async def _read_json(self, request: web.Request) -> dict[str, Any]:
        if request.content_length is not None and request.content_length > MAX_BODY_BYTES:
            raise _json_error(413, "Request too large.")
        try:
            body = await request.json()
        except (json.JSONDecodeError, ValueError):
            raise _json_error(400, "Invalid JSON body.")
        if not isinstance(body, dict):
            raise _json_error(400, "Expected a JSON object.")
        return body

    async def handle_apply(self, request: web.Request) -> web.StreamResponse:
        access = await self._authorize(request, write=True)
        body = await self._read_json(request)
        payload = body.get("config")
        if not isinstance(payload, dict):
            raise _json_error(400, "Missing 'config' object.")
        result = await apply_setup_payload(
            self.bot,
            access.guild,
            payload,
            actor_label=f"{access.session.username} ({access.session.user_id})",
            can_edit_privileged=access.privileged,
            post_reaction_panel=bool(body.get("post_reaction_panel")),
            actor_user_id=access.session.user_id,
        )
        if not result.ok:
            return web.json_response(
                {"ok": False, "errors": result.errors, "warnings": result.warnings},
                status=422,
            )
        return web.json_response(
            {
                "ok": True,
                "warnings": result.warnings,
                "applied": result.applied,
                "config": config_to_web(result.config),
                "license": result.license,
            }
        )

    async def handle_erlc_test(self, request: web.Request) -> web.StreamResponse:
        await self._authorize(request, write=True)
        body = await self._read_json(request)
        server_key = str(body.get("server_key") or "").strip()
        authorization = str(body.get("authorization") or "").strip() or get_global_erlc_authorization()
        if not server_key:
            raise _json_error(400, "Enter a Server Key first.")
        if not authorization:
            raise _json_error(400, "No ER:LC Authorization Key is configured.")
        ok, data = await self.bot.erlc.validate_credentials(authorization, server_key)
        if not ok:
            return web.json_response({"ok": False, "error": str(data)})
        info = data if isinstance(data, dict) else {}
        raw_max = info.get("MaxPlayers")
        max_players = (
            max(60, raw_max)
            if isinstance(raw_max, int) and not isinstance(raw_max, bool)
            else 60
        )
        return web.json_response(
            {
                "ok": True,
                "server_name": info.get("Name"),
                "players": info.get("CurrentPlayers"),
                "max_players": max_players,
            }
        )

    async def handle_upload(self, request: web.Request) -> web.StreamResponse:
        access = await self._authorize(request, write=True)
        slot = request.match_info["slot"]
        if slot not in ALLOWED_UPLOAD_SLOTS:
            raise _json_error(400, "Unknown upload slot.")
        if request.content_length is not None and request.content_length > MAX_UPLOAD_BYTES:
            raise _json_error(413, "Image is too large (max 8 MB).")
        reader = await request.multipart()
        field = await reader.next()
        if field is None or getattr(field, "name", None) != "file":
            raise _json_error(400, "Attach an image in the 'file' field.")
        data = bytearray()
        while True:
            chunk = await field.read_chunk(64 * 1024)  # type: ignore[union-attr]
            if not chunk:
                break
            data.extend(chunk)
            if len(data) > MAX_UPLOAD_BYTES:
                raise _json_error(413, "Image is too large (max 8 MB).")
        try:
            url, raw = validate_and_save_upload(
                bytes(data),
                getattr(field, "filename", "") or "",
                field.headers.get("Content-Type"),
                access.guild.id,
                slot,
                uploads_dir=getattr(self.server, "uploads_dir", None) or DEFAULT_UPLOADS_DIR,
                public_base_url=get_dashboard_base_url(),
            )
        except ValueError as exc:
            raise _json_error(400, str(exc))

        warning: str | None = None
        if slot == "bot_avatar":
            me = getattr(access.guild, "me", None)
            if me is None:
                warning = "Saved, but I couldn't find my member in this server."
            else:
                try:
                    await me.edit(
                        avatar=raw,
                        reason=f"Web setup upload by {access.session.username}",
                    )
                except discord.HTTPException:
                    warning = "Saved, but Discord rejected the avatar change (permissions or rate limit)."
        return web.json_response({"ok": True, "url": url, "warning": warning})
