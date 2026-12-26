"""Web Ban Appeals Portal (/appeal/{guild_id}), Staff Review Dashboard, and One-Click :unban."""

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
from urllib.parse import quote, urlencode

import discord
from aiohttp import web
from discord import ui

from erlc_bot.audit_log import record_audit_event
from erlc_bot.config import DEFAULT_EMBED_ACCENT_COLOUR, GuildConfig, resolve_embed_colour
from erlc_bot.emojis import em
from erlc_bot.permissions import is_erlc_admin, is_erlc_mod
from erlc_bot.utils import is_bot_owner, resolve_text_channel
from erlc_bot.web_push import schedule_push_event

if TYPE_CHECKING:
    from erlc_bot.dashboard import TicketDashboardServer
    from erlc_bot.database import BotDatabase

logger = logging.getLogger(__name__)

DEFAULT_BAN_APPEAL_QUESTIONS: tuple[str, ...] = (
    "Why were you banned from the ER:LC server?",
    "Why do you believe your ban should be lifted?",
    "Anything else staff should know (optional)?",
)
_ROBLOX_USERNAME_RE = re.compile(r"^[A-Za-z0-9_]{1,32}$")


def init_ban_appeals_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS ban_appeals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            discord_user_id INTEGER NULL,
            discord_username TEXT NOT NULL DEFAULT '',
            roblox_username TEXT NOT NULL,
            answers_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'pending',
            reviewer_id TEXT NULL,
            reviewer_name TEXT NULL,
            review_note TEXT NULL,
            unban_executed INTEGER NOT NULL DEFAULT 0,
            unban_detail TEXT NULL,
            review_channel_id INTEGER NULL,
            review_message_id INTEGER NULL,
            created_at REAL NOT NULL,
            reviewed_at REAL NULL
        );
        CREATE INDEX IF NOT EXISTS idx_ban_appeals_guild_status
            ON ban_appeals(guild_id, status, created_at DESC);
        """
    )
    conn.commit()


class BanAppealsStore:
    """SQLite persistence for ER:LC Ban Appeals."""

    def __init__(self, db: BotDatabase) -> None:
        self.db = db
        with self.db._lock:
            init_ban_appeals_tables(self.db._conn)

    @staticmethod
    def _row_to_appeal(row: sqlite3.Row) -> dict[str, Any]:
        try:
            answers = json.loads(row["answers_json"] or "[]")
            if not isinstance(answers, list):
                answers = []
        except json.JSONDecodeError:
            answers = []
        return {
            "id": int(row["id"]),
            "guild_id": int(row["guild_id"]),
            "discord_user_id": row["discord_user_id"],
            "discord_username": str(row["discord_username"] or ""),
            "roblox_username": str(row["roblox_username"]),
            "answers": answers,
            "status": str(row["status"]),
            "reviewer_id": row["reviewer_id"],
            "reviewer_name": row["reviewer_name"],
            "review_note": row["review_note"],
            "unban_executed": bool(row["unban_executed"]),
            "unban_detail": row["unban_detail"],
            "review_channel_id": row["review_channel_id"],
            "review_message_id": row["review_message_id"],
            "created_at": float(row["created_at"]),
            "reviewed_at": row["reviewed_at"],
        }

    def create_appeal(
        self,
        *,
        guild_id: int,
        roblox_username: str,
        answers: list[dict[str, str]],
        discord_user_id: int | None = None,
        discord_username: str = "",
    ) -> dict[str, Any]:
        clean_rbx = roblox_username.strip()[:32]
        if not _ROBLOX_USERNAME_RE.fullmatch(clean_rbx):
            raise ValueError("Roblox username must be 1–32 letters, numbers, or underscores.")
        now = time.time()
        with self.db._lock:
            cur = self.db._conn.execute(
                """
                INSERT INTO ban_appeals (
                    guild_id, discord_user_id, discord_username, roblox_username,
                    answers_json, status, created_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', ?)
                """,
                (
                    int(guild_id),
                    int(discord_user_id) if discord_user_id is not None else None,
                    discord_username.strip()[:120],
                    clean_rbx,
                    json.dumps(answers, ensure_ascii=False),
                    now,
                ),
            )
            self.db._conn.commit()
            row = self.db._conn.execute(
                "SELECT * FROM ban_appeals WHERE id = ?", (int(cur.lastrowid or 0),)
            ).fetchone()
            assert row is not None
            return self._row_to_appeal(row)

    def get_appeal(self, appeal_id: int) -> dict[str, Any] | None:
        with self.db._lock:
            row = self.db._conn.execute(
                "SELECT * FROM ban_appeals WHERE id = ?", (int(appeal_id),)
            ).fetchone()
        return self._row_to_appeal(row) if row is not None else None

    def set_review_message(self, appeal_id: int, channel_id: int, message_id: int) -> None:
        with self.db._lock:
            self.db._conn.execute(
                "UPDATE ban_appeals SET review_channel_id = ?, review_message_id = ? WHERE id = ?",
                (int(channel_id), int(message_id), int(appeal_id)),
            )
            self.db._conn.commit()

    def decide_appeal(
        self,
        appeal_id: int,
        *,
        status: str,
        reviewer_id: int | str,
        reviewer_name: str,
        review_note: str = "",
        unban_executed: bool = False,
        unban_detail: str | None = None,
    ) -> dict[str, Any] | None:
        if status not in {"approved", "denied"}:
            raise ValueError("Invalid appeal decision status.")
        with self.db._lock:
            self.db._conn.execute(
                """
                UPDATE ban_appeals
                SET status = ?, reviewer_id = ?, reviewer_name = ?, review_note = ?,
                    unban_executed = ?, unban_detail = ?, reviewed_at = ?
                WHERE id = ?
                """,
                (
                    status,
                    str(reviewer_id),
                    reviewer_name[:120],
                    review_note.strip()[:500] or None,
                    1 if unban_executed else 0,
                    (unban_detail[:300] if unban_detail else None),
                    time.time(),
                    int(appeal_id),
                ),
            )
            self.db._conn.commit()
        return self.get_appeal(appeal_id)

    def list_appeals(
        self,
        guild_id: int,
        *,
        status: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        where = ["guild_id = ?"]
        params: list[Any] = [int(guild_id)]
        if status in {"pending", "approved", "denied"}:
            where.append("status = ?")
            params.append(status)
        with self.db._lock:
            rows = self.db._conn.execute(
                f"""
                SELECT * FROM ban_appeals
                WHERE {' AND '.join(where)}
                ORDER BY CASE WHEN status = 'pending' THEN 0 ELSE 1 END, created_at DESC
                LIMIT ?
                """,
                [*params, max(1, min(int(limit), 100))],
            ).fetchall()
        return [self._row_to_appeal(r) for r in rows]


_STORE_ATTR = "_ban_appeals_store"


def get_ban_appeals_store(bot_or_db: Any) -> BanAppealsStore:
    db = getattr(bot_or_db, "db", bot_or_db)
    existing = getattr(db, _STORE_ATTR, None)
    if isinstance(existing, BanAppealsStore):
        return existing
    store = BanAppealsStore(db)
    setattr(db, _STORE_ATTR, store)
    return store


def build_ban_appeal_embed(
    appeal: dict[str, Any],
    *,
    config: GuildConfig | None = None,
) -> discord.Embed:
    status = str(appeal.get("status") or "pending")
    badge_map = {
        "pending": ("⏳ Pending Review", discord.Colour.gold()),
        "approved": ("✅ Approved", discord.Colour.green()),
        "denied": ("❌ Denied", discord.Colour.red()),
    }
    badge, fallback_colour = badge_map.get(status, ("⏳ Pending", DEFAULT_EMBED_ACCENT_COLOUR))
    applicant_line = f"**Roblox Username:** `{appeal['roblox_username']}`"
    if appeal.get("discord_user_id"):
        applicant_line += f"\n**Discord:** <@{appeal['discord_user_id']}> (`{appeal['discord_username']}`)"
    elif appeal.get("discord_username"):
        applicant_line += f"\n**Discord:** `{appeal['discord_username']}`"

    embed = discord.Embed(
        title=f"⚖️ Ban Appeal #{appeal['id']} — {badge}",
        description=applicant_line,
        colour=resolve_embed_colour(config, fallback_colour),
        timestamp=datetime.fromtimestamp(float(appeal["created_at"]), tz=timezone.utc),
    )
    for idx, qa in enumerate(appeal.get("answers") or [], start=1):
        if isinstance(qa, dict):
            q = str(qa.get("question") or f"Question {idx}")[:256]
            a = str(qa.get("answer") or "—")[:1000]
            embed.add_field(name=q, value=a or "—", inline=False)

    if status in {"approved", "denied"}:
        rev_line = f"Reviewed by **{appeal.get('reviewer_name') or appeal.get('reviewer_id') or 'Staff'}**"
        if appeal.get("reviewed_at"):
            rev_line += f" (<t:{int(float(appeal['reviewed_at']))}:R>)"
        if appeal.get("review_note"):
            rev_line += f"\n**Note:** {appeal['review_note']}"
        if appeal.get("unban_executed"):
            rev_line += f"\n🎮 In-game `:unban {appeal['roblox_username']}` executed."
        elif appeal.get("unban_detail"):
            rev_line += f"\n⚠️ In-game unban status: {appeal['unban_detail']}"
        embed.add_field(name="Decision", value=rev_line[:1024], inline=False)
    embed.set_footer(text=f"Appeal #{appeal['id']}")
    return embed


async def process_ban_appeal_decision(
    bot: Any,
    guild: discord.Guild,
    appeal_id: int,
    *,
    approve: bool,
    run_unban: bool,
    reviewer_id: int | str,
    reviewer_name: str,
    review_note: str = "",
    source: str = "discord",
) -> dict[str, Any]:
    """Approve (optionally running `:unban` in ER:LC) or deny a ban appeal."""
    store = get_ban_appeals_store(bot)
    appeal = await bot.db.run(store.get_appeal, int(appeal_id))
    if appeal is None or int(appeal["guild_id"]) != int(guild.id):
        return {"ok": False, "error": f"Ban Appeal #{appeal_id} not found."}
    if appeal["status"] != "pending":
        return {"ok": False, "error": f"Ban Appeal #{appeal_id} is already {appeal['status']}."}

    cfg = bot.config_store.get(guild.id) if hasattr(bot, "config_store") else None
    unban_executed = False
    unban_detail: str | None = None
    if approve and run_unban:
        rbx = appeal["roblox_username"]
        if cfg is not None and cfg.has_credentials() and _ROBLOX_USERNAME_RE.fullmatch(rbx):
            ok, detail = await bot.erlc.run_command(
                cfg.resolve_authorization(), cfg.server_key, f":unban {rbx}"
            )
            unban_executed = bool(ok)
            unban_detail = "Unbanned in-game" if ok else f"Failed: {detail}"
        else:
            unban_detail = "Skipped (ER:LC credentials not configured)"

    updated = await bot.db.run(
        store.decide_appeal,
        int(appeal_id),
        status=("approved" if approve else "denied"),
        reviewer_id=reviewer_id,
        reviewer_name=reviewer_name,
        review_note=review_note,
        unban_executed=unban_executed,
        unban_detail=unban_detail,
    )
    if updated is None:
        return {"ok": False, "error": "Could not update ban appeal."}

    # Update Discord review card if posted
    if updated.get("review_channel_id") and updated.get("review_message_id"):
        ch = resolve_text_channel(guild, int(updated["review_channel_id"]), bot=bot)
        if ch is not None:
            try:
                msg = ch.get_partial_message(int(updated["review_message_id"]))
                await msg.edit(
                    embed=build_ban_appeal_embed(updated, config=cfg),
                    view=build_ban_appeal_review_view(guild.id, updated["id"], finalized=True),
                )
            except discord.HTTPException:
                pass

    # DM the appellant if Discord user ID is known
    if updated.get("discord_user_id"):
        try:
            user = bot.get_user(int(updated["discord_user_id"])) or await bot.fetch_user(
                int(updated["discord_user_id"])
            )
            if user is not None:
                dm_embed = discord.Embed(
                    title=(
                        f"✅ Your Ban Appeal for {guild.name} Was Approved"
                        if approve
                        else f"❌ Your Ban Appeal for {guild.name} Was Denied"
                    ),
                    description=(
                        f"Your ER:LC ban appeal for **`{updated['roblox_username']}`** has been **{'approved' if approve else 'denied'}**."
                        + ("\n🎮 Your in-game ban has been lifted automatically." if unban_executed else "")
                    ),
                    colour=discord.Colour.green() if approve else discord.Colour.red(),
                    timestamp=datetime.now(timezone.utc),
                )
                if review_note.strip():
                    dm_embed.add_field(name="Staff Note", value=review_note.strip()[:500], inline=False)
                await user.send(embed=dm_embed)
        except Exception:
            logger.debug("Could not DM appellant for appeal #%s", appeal_id, exc_info=True)

    await record_audit_event(
        bot,
        guild.id,
        category="appeals",
        action=("appeal.approve" if approve else "appeal.deny"),
        actor_id=reviewer_id,
        actor_name=reviewer_name,
        source=source,
        target=updated["roblox_username"],
        summary=f"{'Approved' if approve else 'Denied'} Ban Appeal #{updated['id']} for {updated['roblox_username']}"
        + (" (+ :unban)" if unban_executed else ""),
        details={"unban_executed": unban_executed, "note": review_note.strip() or None},
    )
    return {"ok": True, "appeal": updated}


class BanAppealDecisionModal(ui.Modal):
    note: ui.TextInput[Any] = ui.TextInput(
        label="Staff Decision Note (sent to appellant)",
        placeholder="Optional note explaining the decision...",
        required=False,
        max_length=400,
        style=discord.TextStyle.paragraph,
    )

    def __init__(self, bot: Any, guild_id: int, appeal_id: int, *, approve: bool, run_unban: bool) -> None:
        title = (
            "Approve & Unban Appeal"
            if (approve and run_unban)
            else ("Approve Ban Appeal" if approve else "Deny Ban Appeal")
        )
        super().__init__(title=title)
        self.bot = bot
        self.guild_id = guild_id
        self.appeal_id = appeal_id
        self.approve = approve
        self.run_unban = run_unban

    async def on_submit(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        if guild is None:
            return
        await interaction.response.defer(ephemeral=True)
        res = await process_ban_appeal_decision(
            self.bot,
            guild,
            self.appeal_id,
            approve=self.approve,
            run_unban=self.run_unban,
            reviewer_id=interaction.user.id,
            reviewer_name=str(interaction.user),
            review_note=str(self.note.value or ""),
            source="discord",
        )
        if not res["ok"]:
            await interaction.followup.send(f"{em('failure', '❌')} {res['error']}", ephemeral=True)
            return
        appeal = res["appeal"]
        extra = " and ran `:unban` in-game" if appeal.get("unban_executed") else ""
        await interaction.followup.send(
            f"{em('checkmark', '✅')} Ban Appeal **#{appeal['id']}** ({appeal['roblox_username']}) **{appeal['status']}**{extra}.",
            ephemeral=True,
        )


class BanAppealActionButton(
    ui.DynamicItem[ui.Button[Any]],
    template=r"v6:appeal:(?P<action>approve_unban|approve|deny):(?P<guild_id>\d+):(?P<appeal_id>\d+)",
):
    def __init__(self, action: str, guild_id: int, appeal_id: int, *, disabled: bool = False) -> None:
        self.action = action
        self.guild_id = guild_id
        self.appeal_id = appeal_id
        meta = {
            "approve_unban": ("Approve & :unban", discord.ButtonStyle.success, "🎮"),
            "approve": ("Approve Only", discord.ButtonStyle.primary, "✅"),
            "deny": ("Deny", discord.ButtonStyle.danger, "❌"),
        }
        label, style, emoji = meta[action]
        super().__init__(
            ui.Button(
                label=label,
                style=style,
                emoji=emoji,
                disabled=disabled,
                custom_id=f"v6:appeal:{action}:{guild_id}:{appeal_id}",
            )
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: ui.Item[Any],
        match: re.Match[str],
    ) -> BanAppealActionButton:
        return cls(
            match.group("action"),
            int(match.group("guild_id")),
            int(match.group("appeal_id")),
            disabled=bool(getattr(item, "disabled", False)),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: Any = interaction.client
        guild = interaction.guild
        if guild is None or not isinstance(interaction.user, discord.Member):
            return
        cfg = bot.config_store.get(guild.id) if hasattr(bot, "config_store") else None
        if not (is_erlc_mod(interaction.user, cfg) or is_erlc_admin(interaction.user, cfg)):
            await interaction.response.send_message(
                f"{em('failure', '❌')} Only ER:LC staff can review ban appeals.",
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(
            BanAppealDecisionModal(
                bot,
                self.guild_id,
                self.appeal_id,
                approve=(self.action != "deny"),
                run_unban=(self.action == "approve_unban"),
            )
        )


def build_ban_appeal_review_view(
    guild_id: int,
    appeal_id: int,
    *,
    finalized: bool = False,
) -> ui.View:
    view = ui.View(timeout=None)
    view.add_item(BanAppealActionButton("approve_unban", guild_id, appeal_id, disabled=finalized))
    view.add_item(BanAppealActionButton("approve", guild_id, appeal_id, disabled=finalized))
    view.add_item(BanAppealActionButton("deny", guild_id, appeal_id, disabled=finalized))
    return view


BAN_APPEAL_DYNAMIC_ITEMS: tuple[type[ui.DynamicItem[Any]], ...] = (BanAppealActionButton,)


async def post_ban_appeal_review_card(
    bot: Any,
    guild: discord.Guild,
    config: GuildConfig,
    appeal: dict[str, Any],
) -> None:
    target_ch_id = config.ban_appeal_channel_id or config.log_channel_id
    if not target_ch_id:
        return
    ch = resolve_text_channel(guild, target_ch_id, bot=bot)
    if ch is None:
        return
    ping_text = " ".join(f"<@&{rid}>" for rid in config.ban_appeal_ping_role_ids) or None
    embed = build_ban_appeal_embed(appeal, config=config)
    view = build_ban_appeal_review_view(guild.id, appeal["id"], finalized=False)
    try:
        msg = await ch.send(
            content=ping_text,
            embed=embed,
            view=view,
            allowed_mentions=discord.AllowedMentions(roles=True, users=False, everyone=False),
        )
        store = get_ban_appeals_store(bot)
        await bot.db.run(store.set_review_message, appeal["id"], ch.id, msg.id)
    except discord.HTTPException:
        logger.warning("Could not post ban appeal #%s in guild %s", appeal["id"], guild.id, exc_info=True)


# ---------------------------------------------------------------------------
# Web Routes: Public /appeal/{guild_id} & Staff /dashboard/{guild_id}/appeals
# ---------------------------------------------------------------------------


def register_ban_appeals_routes(
    dashboard: TicketDashboardServer,
    app: web.Application,
) -> None:
    """Register public Ban Appeal portal and staff Ban Appeal management routes."""

    async def handle_public_appeal_get(request: web.Request) -> web.StreamResponse:
        from erlc_bot.dashboard import _layout_page

        raw_gid = request.match_info["guild_id"]
        if not raw_gid.isdigit():
            raise web.HTTPNotFound(text="Server not found.")
        gid = int(raw_gid)
        guild = dashboard.bot.get_guild(gid)
        config = dashboard.bot.config_store.get(gid)
        if guild is None or config is None or not config.ban_appeals_enabled:
            body = """
            <section class="card" style="max-width:600px;margin:40px auto;text-align:center;">
              <h1>Ban Appeals Unavailable</h1>
              <p class="muted">This server has not enabled its ER:LC Ban Appeals portal yet.</p>
              <a class="btn btn-ghost" href="/servers">Browse Server Library</a>
            </section>
            """
            return web.Response(
                status=404,
                text=_layout_page(title="Ban Appeals Unavailable", body_html=body),
                content_type="text/html",
            )

        session = await dashboard._get_session_async(request)
        submitted_id = request.query.get("submitted", "").strip()
        err = request.query.get("err", "").strip()
        questions = config.ban_appeal_questions or list(DEFAULT_BAN_APPEAL_QUESTIONS)
        intro = config.ban_appeal_intro or (
            "Submit an honest and respectful appeal for your ER:LC in-game ban. "
            "If you log in with Discord before submitting, Vector will DM you once staff review your appeal."
        )

        if submitted_id:
            body = f"""
            <section class="card" style="max-width:640px;margin:32px auto;text-align:center;">
              <div style="font-size:36px;margin-bottom:8px;">⚖️</div>
              <h1 style="margin:0 0 8px;">Ban Appeal #{html.escape(submitted_id)} Submitted</h1>
              <p class="muted" style="line-height:1.6;">
                Your appeal for <strong>{html.escape(guild.name)}</strong> has been sent to the staff team for review.
                {"You will receive a Discord DM once a decision is made." if session is not None else ""}
              </p>
              <div style="margin-top:18px;display:flex;gap:10px;justify-content:center;flex-wrap:wrap;">
                <a class="btn btn-ghost" href="/servers">Browse Server Library</a>
                <a class="btn btn-primary" href="/">Return Home</a>
              </div>
            </section>
            """
            return web.Response(
                text=_layout_page(
                    title=f"Appeal Submitted — {guild.name}",
                    body_html=body,
                    session=session,
                    is_owner=dashboard._is_owner_session(session),
                ),
                content_type="text/html",
            )

        login_banner = (
            f'<div class="alert alert-ok" style="margin-bottom:14px;">Signed in as <strong>{html.escape(session.global_name)}</strong> — you will receive a DM when staff review your appeal.</div>'
            if session is not None
            else f'<div class="card" style="margin-bottom:14px;display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;"><span class="muted" style="font-size:13px;">Sign in with Discord (optional) to receive a DM notification on your appeal decision.</span><a class="btn btn-ghost btn-sm" href="/auth/login?next={quote(f"/appeal/{guild.id}")}">Sign in with Discord</a></div>'
        )
        err_html = f'<div class="alert">{html.escape(err)}</div>' if err else ""

        q_fields: list[str] = []
        for idx, q_text in enumerate(questions):
            req = "" if "optional" in q_text.lower() else " required"
            q_fields.append(
                f"""
                <div style="margin-bottom:14px;">
                  <label style="display:block;font-weight:600;font-size:14px;margin-bottom:6px;">{html.escape(q_text)}</label>
                  <textarea class="input" name="q_{idx}" rows="4" maxlength="1000"{req} placeholder="Write your response..."></textarea>
                </div>
                """
            )

        discord_field = (
            ""
            if session is not None
            else """
            <div style="margin-bottom:14px;">
              <label style="display:block;font-weight:600;font-size:14px;margin-bottom:6px;">Discord Username (optional)</label>
              <input class="input" type="text" name="discord_username" maxlength="80" placeholder="e.g. player123">
            </div>
            """
        )

        body = f"""
        <div style="max-width:700px;margin:24px auto;">
          <div class="card" style="margin-bottom:16px;">
            <span class="pill pill-accent">ER:LC Ban Appeals</span>
            <h1 style="margin:10px 0 6px;">{html.escape(guild.name)} — Ban Appeal</h1>
            <p class="muted" style="margin:0;line-height:1.6;">{html.escape(intro)}</p>
          </div>
          {login_banner}
          {err_html}
          <form method="post" action="/appeal/{guild.id}" class="card">
            <div style="margin-bottom:14px;">
              <label style="display:block;font-weight:600;font-size:14px;margin-bottom:6px;">Roblox Username *</label>
              <input class="input" type="text" name="roblox_username" required maxlength="32" pattern="[A-Za-z0-9_]{{1,32}}" placeholder="Exact Roblox username (letters, numbers, underscores)">
            </div>
            {discord_field}
            {"".join(q_fields)}
            <button class="btn btn-primary" type="submit">Submit Ban Appeal</button>
          </form>
        </div>
        """
        return web.Response(
            text=_layout_page(
                title=f"Ban Appeal — {guild.name}",
                body_html=body,
                session=session,
                is_owner=dashboard._is_owner_session(session),
            ),
            content_type="text/html",
        )

    async def handle_public_appeal_post(request: web.Request) -> web.StreamResponse:
        raw_gid = request.match_info["guild_id"]
        if not raw_gid.isdigit():
            raise web.HTTPNotFound(text="Server not found.")
        gid = int(raw_gid)
        guild = dashboard.bot.get_guild(gid)
        config = dashboard.bot.config_store.get(gid)
        if guild is None or config is None or not config.ban_appeals_enabled:
            raise web.HTTPNotFound(text="Ban appeals are not enabled for this server.")

        session = await dashboard._get_session_async(request)
        form = await request.post()
        roblox_username = str(form.get("roblox_username") or "").strip()
        if not _ROBLOX_USERNAME_RE.fullmatch(roblox_username):
            raise web.HTTPFound(
                f"/appeal/{gid}?err={quote('Please enter a valid Roblox username (1–32 letters, numbers, or underscores).')}"
            )

        questions = config.ban_appeal_questions or list(DEFAULT_BAN_APPEAL_QUESTIONS)
        answers: list[dict[str, str]] = []
        for idx, q_text in enumerate(questions):
            ans = str(form.get(f"q_{idx}") or "").strip()[:1000]
            if not ans and "optional" not in q_text.lower():
                raise web.HTTPFound(
                    f"/appeal/{gid}?err={quote('Please answer all required appeal questions.')}"
                )
            answers.append({"question": q_text, "answer": ans or "—"})

        discord_uid = session.user_id if session is not None else None
        discord_uname = (
            session.global_name
            if session is not None
            else str(form.get("discord_username") or "").strip()[:80]
        )

        store = get_ban_appeals_store(dashboard.bot)
        appeal = await dashboard.bot.db.run(
            store.create_appeal,
            guild_id=gid,
            roblox_username=roblox_username,
            answers=answers,
            discord_user_id=discord_uid,
            discord_username=discord_uname,
        )
        await post_ban_appeal_review_card(dashboard.bot, guild, config, appeal)
        await record_audit_event(
            dashboard.bot,
            gid,
            category="appeals",
            action="appeal.submit",
            actor_id=(discord_uid or ""),
            actor_name=(discord_uname or roblox_username),
            source="web",
            target=roblox_username,
            summary=f"Submitted Ban Appeal #{appeal['id']} for {roblox_username}",
        )
        schedule_push_event(
            dashboard.bot,
            gid,
            event_type="ban_appeal",
            title=f"⚖️ New Ban Appeal — {guild.name}",
            body=f"{roblox_username} submitted Ban Appeal #{appeal['id']}.",
            url=f"/dashboard/{gid}/appeals",
            tag=f"appeal-{gid}-{appeal['id']}",
        )
        raise web.HTTPFound(f"/appeal/{gid}?submitted={appeal['id']}")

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
            raise web.HTTPForbidden(text="No access to this server.")
        is_staff, is_admin = await dashboard._resolve_guild_access(
            guild, session.user_id, oauth_guild
        )
        if not is_staff and not owner_override:
            raise web.HTTPForbidden(text="Staff access required.")
        return session, guild, (is_admin or owner_override)

    async def handle_dashboard_appeals(request: web.Request) -> web.StreamResponse:
        from erlc_bot.dashboard import _layout_page

        session, guild, is_admin = await _require_staff(request)
        config = dashboard.bot.config_store.get(guild.id) or GuildConfig()
        status_filter = request.query.get("status", "all").strip().lower() or "all"
        flash = request.query.get("msg", "").strip()
        err = request.query.get("err", "").strip()

        store = get_ban_appeals_store(dashboard.bot)
        appeals = await dashboard.bot.db.run(
            store.list_appeals,
            guild.id,
            status=("" if status_filter == "all" else status_filter),
            limit=50,
        )

        public_url = f"{dashboard.base_url}/appeal/{guild.id}"
        channel_options = ['<option value="">(Use default Log Channel)</option>']
        for ch in sorted(guild.text_channels, key=lambda c: c.position):
            sel = " selected" if config.ban_appeal_channel_id == ch.id else ""
            channel_options.append(f'<option value="{ch.id}"{sel}>#{html.escape(ch.name)}</option>')

        questions_text = "\n".join(config.ban_appeal_questions or list(DEFAULT_BAN_APPEAL_QUESTIONS))
        config_card = (
            f"""
            <div class="card" style="margin-bottom:18px;">
              <h3 style="margin:0 0 12px;">⚙️ Ban Appeals Portal Settings</h3>
              <form method="post" action="/dashboard/{guild.id}/appeals/config" style="display:flex;flex-direction:column;gap:12px;">
                <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
                <div style="display:flex;flex-wrap:wrap;gap:18px;">
                  <label style="display:flex;align-items:center;gap:8px;cursor:pointer;">
                    <input type="checkbox" name="ban_appeals_enabled" value="1"{" checked" if config.ban_appeals_enabled else ""}>
                    <span><strong>Enable Public Ban Appeals Portal</strong></span>
                  </label>
                  <label style="display:flex;align-items:center;gap:8px;cursor:pointer;">
                    <input type="checkbox" name="ban_appeal_auto_unban" value="1"{" checked" if config.ban_appeal_auto_unban else ""}>
                    <span>Default to automatic <code>:unban</code> in ER:LC on approval</span>
                  </label>
                </div>
                <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:12px;">
                  <div>
                    <label class="muted" style="font-size:12px;display:block;margin-bottom:4px;">Review Channel</label>
                    <select class="input" name="ban_appeal_channel_id">{"".join(channel_options)}</select>
                  </div>
                  <div>
                    <label class="muted" style="font-size:12px;display:block;margin-bottom:4px;">Public Appeal Link</label>
                    <input class="input" type="text" readonly value="{html.escape(public_url)}">
                  </div>
                </div>
                <div>
                  <label class="muted" style="font-size:12px;display:block;margin-bottom:4px;">Intro Text</label>
                  <input class="input" type="text" name="ban_appeal_intro" value="{html.escape(config.ban_appeal_intro or '')}" placeholder="Shown at the top of /appeal/{guild.id}">
                </div>
                <div>
                  <label class="muted" style="font-size:12px;display:block;margin-bottom:4px;">Appeal Questions (one per line)</label>
                  <textarea class="input" name="ban_appeal_questions" rows="4">{html.escape(questions_text)}</textarea>
                </div>
                <div><button class="btn btn-primary btn-sm" type="submit">Save Portal Settings</button></div>
              </form>
            </div>
            """
            if is_admin
            else ""
        )

        appeal_cards: list[str] = []
        for a in appeals:
            st = a["status"]
            pill = {
                "pending": '<span class="pill" style="background:rgba(234,179,8,.18);color:#fde047;">Pending</span>',
                "approved": '<span class="pill pill-open">Approved</span>',
                "denied": '<span class="pill" style="background:rgba(239,68,68,.18);color:#fca5a5;">Denied</span>',
            }.get(st, '<span class="pill">Pending</span>')
            qa_html = "".join(
                f'<div style="margin-top:8px;"><div class="muted" style="font-size:12px;">{html.escape(str(qa.get("question", "")))}</div><div style="font-size:14px;white-space:pre-wrap;">{html.escape(str(qa.get("answer", "")))}</div></div>'
                for qa in (a.get("answers") or [])
                if isinstance(qa, dict)
            )
            decision_html = ""
            if st == "pending":
                decision_html = f"""
                <form method="post" action="/dashboard/{guild.id}/appeals/{a['id']}/decide" style="margin-top:12px;padding-top:12px;border-top:1px solid var(--border);display:flex;flex-wrap:wrap;gap:8px;align-items:center;">
                  <input type="hidden" name="csrf_token" value="{html.escape(session.csrf_token)}">
                  <input class="input" type="text" name="review_note" placeholder="Optional staff note (DMed to appellant)..." style="flex:1;min-width:200px;">
                  <button class="btn btn-primary btn-sm" type="submit" name="decision" value="approve_unban">🎮 Approve &amp; :unban</button>
                  <button class="btn btn-ghost btn-sm" type="submit" name="decision" value="approve">✅ Approve Only</button>
                  <button class="btn btn-ghost btn-sm" type="submit" name="decision" value="deny">❌ Deny</button>
                </form>
                """
            else:
                unban_badge = (
                    ' <span class="pill pill-accent">🎮 :unban ran</span>'
                    if a.get("unban_executed")
                    else ""
                )
                note_part = (
                    f'<div class="muted" style="font-size:13px;margin-top:4px;">Note: {html.escape(str(a["review_note"]))}</div>'
                    if a.get("review_note")
                    else ""
                )
                decision_html = f"""
                <div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--border);font-size:13px;">
                  Reviewed by <strong>{html.escape(str(a.get('reviewer_name') or 'Staff'))}</strong>{unban_badge}
                  {note_part}
                </div>
                """
            appeal_cards.append(
                f"""
                <div class="card" style="margin-bottom:12px;">
                  <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:8px;">
                    <div>
                      <strong>Appeal #{a['id']}</strong> — <code>{html.escape(a['roblox_username'])}</code>
                      {f'<span class="muted" style="font-size:12px;margin-left:8px;">Discord: {html.escape(a["discord_username"])}</span>' if a.get("discord_username") else ""}
                    </div>
                    <div style="display:flex;gap:8px;align-items:center;">
                      {pill}
                      <time class="muted" style="font-size:12px;" data-ts="{int(a['created_at'])}" data-fmt="relative"></time>
                    </div>
                  </div>
                  {qa_html}
                  {decision_html}
                </div>
                """
            )

        flash_html = (
            f'<div class="alert alert-ok">{html.escape(flash)}</div>'
            if flash
            else (f'<div class="alert">{html.escape(err)}</div>' if err else "")
        )

        body = f"""
        <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:12px;margin-bottom:18px;">
          <div>
            <a class="meta-pill" href="/dashboard/{guild.id}">← Back to {html.escape(guild.name)}</a>
            <h1 style="margin:10px 0 4px;">⚖️ ER:LC Ban Appeals</h1>
            <p class="muted" style="margin:0;">Configure your public ban appeal form and approve appeals with one-click in-game <code>:unban</code>.</p>
          </div>
          <div style="display:flex;gap:8px;flex-wrap:wrap;">
            <a class="btn btn-ghost btn-sm" href="/appeal/{guild.id}" target="_blank" rel="noopener noreferrer">Open Public Form ↗</a>
            <a class="btn btn-ghost btn-sm" href="/dashboard/{guild.id}/cases">Mod Cases →</a>
          </div>
        </div>
        {flash_html}
        {config_card}
        <div class="filter-row" style="margin-bottom:14px;">
          <a class="filter-btn{" active" if status_filter == "all" else ""}" href="/dashboard/{guild.id}/appeals">All</a>
          <a class="filter-btn{" active" if status_filter == "pending" else ""}" href="/dashboard/{guild.id}/appeals?status=pending">Pending</a>
          <a class="filter-btn{" active" if status_filter == "approved" else ""}" href="/dashboard/{guild.id}/appeals?status=approved">Approved</a>
          <a class="filter-btn{" active" if status_filter == "denied" else ""}" href="/dashboard/{guild.id}/appeals?status=denied">Denied</a>
        </div>
        {"".join(appeal_cards) if appeal_cards else '<div class="empty">No ban appeals submitted yet.</div>'}
        """
        return web.Response(
            text=_layout_page(
                title=f"Ban Appeals — {guild.name}",
                body_html=body,
                session=session,
                is_owner=dashboard._is_owner_session(session),
            ),
            content_type="text/html",
        )

    async def handle_appeals_config(request: web.Request) -> web.StreamResponse:
        session, guild, is_admin = await _require_staff(request)
        if not is_admin:
            raise web.HTTPForbidden(text="Admin access required.")
        form = await request.post()
        if not hmac.compare_digest(str(form.get("csrf_token") or ""), session.csrf_token):
            raise web.HTTPForbidden(text="Invalid CSRF token.")
        config = dashboard.bot.config_store.get(guild.id) or GuildConfig()
        config.ban_appeals_enabled = str(form.get("ban_appeals_enabled") or "") == "1"
        config.ban_appeal_auto_unban = str(form.get("ban_appeal_auto_unban") or "") == "1"
        raw_ch = str(form.get("ban_appeal_channel_id") or "").strip()
        config.ban_appeal_channel_id = int(raw_ch) if raw_ch.isdigit() else None
        config.ban_appeal_intro = str(form.get("ban_appeal_intro") or "").strip()[:600] or None
        raw_qs = str(form.get("ban_appeal_questions") or "")
        config.ban_appeal_questions = [
            line.strip()[:200] for line in raw_qs.splitlines() if line.strip()
        ][:10]
        dashboard.bot.config_store.guilds[str(guild.id)] = config
        await dashboard.bot.config_store.save_async(guild.id)
        await record_audit_event(
            dashboard.bot,
            guild.id,
            category="appeals",
            action="appeals.config",
            actor_id=session.user_id,
            actor_name=session.global_name,
            source="web",
            summary=f"Updated Ban Appeals portal settings (enabled={config.ban_appeals_enabled})",
        )
        raise web.HTTPFound(f"/dashboard/{guild.id}/appeals?msg={quote('Ban Appeals settings saved.')}")

    async def handle_appeal_decide(request: web.Request) -> web.StreamResponse:
        session, guild, _ = await _require_staff(request)
        form = await request.post()
        if not hmac.compare_digest(str(form.get("csrf_token") or ""), session.csrf_token):
            raise web.HTTPForbidden(text="Invalid CSRF token.")
        raw_id = request.match_info["appeal_id"]
        if not raw_id.isdigit():
            raise web.HTTPBadRequest(text="Invalid appeal ID.")
        decision = str(form.get("decision") or "").strip().lower()
        note = str(form.get("review_note") or "").strip()
        if decision not in {"approve_unban", "approve", "deny"}:
            raise web.HTTPBadRequest(text="Invalid decision.")
        res = await process_ban_appeal_decision(
            dashboard.bot,
            guild,
            int(raw_id),
            approve=(decision != "deny"),
            run_unban=(decision == "approve_unban"),
            reviewer_id=session.user_id,
            reviewer_name=session.global_name,
            review_note=note,
            source="web",
        )
        if not res["ok"]:
            raise web.HTTPFound(f"/dashboard/{guild.id}/appeals?{urlencode({'err': res['error']})}")
        appeal = res["appeal"]
        msg = f"Appeal #{appeal['id']} {appeal['status']}" + (" (+ :unban executed)." if appeal.get("unban_executed") else ".")
        raise web.HTTPFound(f"/dashboard/{guild.id}/appeals?{urlencode({'msg': msg})}")

    app.router.add_get("/appeal/{guild_id}", handle_public_appeal_get)
    app.router.add_post("/appeal/{guild_id}", handle_public_appeal_post)
    app.router.add_get("/dashboard/{guild_id}/appeals", handle_dashboard_appeals)
    app.router.add_post("/dashboard/{guild_id}/appeals/config", handle_appeals_config)
    app.router.add_post("/dashboard/{guild_id}/appeals/{appeal_id}/decide", handle_appeal_decide)
