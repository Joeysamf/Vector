from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import signal
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

from erlc_bot.autoroles import (
    build_autorole_group,
    handle_member_join_autoroles,
    handle_raw_reaction_role,
)
from erlc_bot.cogs import (
    register_admin_commands,
    register_erlc_commands,
    register_music_commands,
    register_session_commands,
)
from erlc_bot.cogs.erlc_commands import normalize_erlc_command
from erlc_bot.config import ConfigStore, GuildConfig, resolve_embed_colour
from erlc_bot.dashboard import TicketDashboardServer
from erlc_bot.database import BotDatabase
from erlc_bot.emojis import em, load_application_emojis
from erlc_bot.erlc_api import ErlcClient
from erlc_bot.erlc_intel import (
    get_erlc_intel_store,
    run_erlc_automation_tick,
    run_scheduled_ssu_tick,
)
from erlc_bot.erlc_logs import poll_guild_erlc_logs
from erlc_bot.feedback import (
    PANEL_TITLE as FEEDBACK_PANEL_TITLE,
    SpamReportButton,
    build_staff_group,
    post_or_update_feedback_panel,
    sticky_repost_feedback_panel,
)
from erlc_bot.licensing import (
    EXEMPT_COMMANDS,
    LicenseGate,
    LicenseValidationError,
    feature_for_command,
)
from erlc_bot.lifecycle import (
    META_LAST_COMMIT_SHA,
    META_LAST_SHUTDOWN_AT,
    META_LAST_STATE,
    CommitInfo,
    build_lifecycle_webhook_payload,
    classify_startup_event,
    enrich_commit_message,
    read_local_git_commit,
    send_lifecycle_webhook,
)
from erlc_bot.audit_log import get_audit_log_store, record_audit_event
from erlc_bot.backups import run_scheduled_backup_tick
from erlc_bot.ban_appeals import BAN_APPEAL_DYNAMIC_ITEMS
from erlc_bot.mod_scenes import ModSceneManager
from erlc_bot.moderation import MODERATION_DYNAMIC_ITEMS, register_moderation_commands
from erlc_bot.music import MusicManager
from erlc_bot.music_sources import cleanup_stale_audio_cache
from erlc_bot.permissions import can_run_erlc_command, is_erlc_mod
from erlc_bot.staff_apps import (
    STAFF_OPS_DYNAMIC_ITEMS,
    register_staff_apps_commands,
    run_weekly_quota_digest_tick,
)
from erlc_bot.staff_management import register_staff_management_commands
from erlc_bot.staff_shifts import (
    SHIFT_AND_LOA_DYNAMIC_ITEMS,
    build_loa_group,
    build_shift_group,
)
from erlc_bot.stats_channels import (
    update_join_code_channel,
    update_member_count_channel,
)
from erlc_bot.status_monitor import (
    META_STATUS_WEBHOOK_MESSAGE_ID,
    META_STATUS_WEBHOOK_URL_HASH,
    build_live_status_webhook_payload,
    resolve_status_interval_seconds,
    resolve_status_webhook_url,
    upsert_status_webhook_message,
    webhook_url_hash,
)
from erlc_bot.suggestions import (
    SUGGESTIONS_DYNAMIC_ITEMS,
    register_suggestions_commands,
)
from erlc_bot.tickets import (
    TICKET_DYNAMIC_ITEMS,
    build_escalate_command,
    build_ticket_group,
    check_stale_tickets_for_guild,
    post_or_update_ticket_panel,
)
from erlc_bot.tickets_extras import TICKET_EXTRAS_DYNAMIC_ITEMS
from erlc_bot.transcripts import TranscriptStore
from erlc_bot.utils import is_bot_owner, resolve_log_channel, safe_http_url
from erlc_bot.views import (
    ServerStatusView,
    SessionView,
    UpdateDmOptOutButton,
    VoteButton,
)
from erlc_bot.welcome import handle_member_join_welcome

load_dotenv()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logging.getLogger("discord").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "guilds.json"
STATUS_REFRESH_SECONDS = 30
ERLC_LOGS_POLL_SECONDS = 45
PANEL_REFRESH_SECONDS = 600
COMMAND_DELETE_DELAY_SECONDS = 5.0
STATUS_LOOP_CONCURRENCY = 8
ERLC_LOGS_CONCURRENCY = 6
LICENSE_HEARTBEAT_SECONDS = 60
DEFAULT_OWNER_CONTACT_ID = 855200534004891698
DEFAULT_OWNER_CONTACT_NAME = "Joeysamf"
# Exit code (BSD EX_CONFIG) used for non-retryable config/auth errors so
# systemd's RestartPreventExitStatus=78 halts immediately instead of looping.
EXIT_CODE_FATAL_CONFIG = 78

__all__ = [
    "EXIT_CODE_FATAL_CONFIG",
    "ErlcBot",
    "LicensedCommandTree",
    "main",
    "normalize_erlc_command",
]


class LicensedCommandTree(app_commands.CommandTree):
    """CommandTree that enforces license activation, feature toggles, and usage tracking."""

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        license_gate = getattr(self.client, "license", None)
        if license_gate is None or license_gate.is_disabled:
            return True

        cmd = interaction.command
        if cmd is None:
            return True

        root = getattr(cmd, "root_parent", None)
        top_name = (root.name if root is not None else cmd.name).lower()
        if top_name in EXEMPT_COMMANDS:
            return True

        guild = interaction.guild
        if guild is None:
            return True

        if is_bot_owner(interaction.user, self.client):
            qualified = getattr(cmd, "qualified_name", top_name)
            license_gate.record_usage(guild.id, qualified)
            return True

        if top_name == "setup" and license_gate.can_run_setup(guild.id):
            return True

        feature = feature_for_command(top_name)
        decision = license_gate.check_guild_access(guild.id, feature=feature)
        if not decision.allowed:
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(decision.reason, ephemeral=True)
                else:
                    await interaction.response.send_message(decision.reason, ephemeral=True)
            except discord.HTTPException:
                pass
            return False

        qualified = getattr(cmd, "qualified_name", top_name)
        license_gate.record_usage(guild.id, qualified, license_id=decision.license_id)
        return True


class ErlcBot(commands.Bot):
    """Discord bot for ER:LC server management with Components V2 live cards."""

    def __init__(
        self,
        config_path: Path = DEFAULT_CONFIG_PATH,
        *,
        db_path: Path | None = None,
        transcripts_dir: Path | None = None,
        enable_dashboard: bool = True,
        enable_lifecycle_webhooks: bool | None = None,
        license_mode: str | None = None,
        license_owner_ids: set[int] | None = None,
        license_exempt_guild_ids: set[int] | None = None,
        license_key: str | None = None,
        license_server_url: str | None = None,
    ) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.members = os.getenv("DISCORD_MEMBERS_INTENT", "1").strip() != "0"
        super().__init__(
            command_prefix=";",
            intents=intents,
            help_command=None,
            tree_cls=LicensedCommandTree,
        )

        data_dir = config_path.parent / "data"
        self.db = BotDatabase(db_path or (data_dir / "bot.db"))
        self.config_store = ConfigStore(config_path, db=self.db)
        self.transcript_store = TranscriptStore(
            transcripts_dir or (data_dir / "transcripts"),
            db=self.db,
        )
        self.license = LicenseGate(
            self,
            mode=license_mode,
            owner_ids=license_owner_ids,
            exempt_guild_ids=license_exempt_guild_ids,
            license_key=license_key,
            server_url=license_server_url,
        )
        self.erlc = ErlcClient()
        self.music = MusicManager(self)
        self.mod_scenes = ModSceneManager(self)
        self.dashboard = TicketDashboardServer(self) if enable_dashboard else None
        self.session_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._feedback_sticky_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._feedback_sticky_posting: set[int] = set()
        self._feedback_sticky_last_post: dict[int, float] = {}
        self._feedback_sticky_debounce_tasks: dict[int, asyncio.Task[Any]] = {}
        self.feedback_sticky_debounce_seconds: float = 3.0
        self._last_batched_log_poll: dict[int, float] = {}
        self._panel_fingerprints: dict[tuple[int, str], str] = {}
        self.command_delete_delay: float = COMMAND_DELETE_DELAY_SECONDS
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._commands_registered: bool = False
        self._started_at: float = time.monotonic()
        self._enable_lifecycle_webhooks: bool = (
            (not bool(os.getenv("PYTEST_CURRENT_TEST")))
            if enable_lifecycle_webhooks is None
            else bool(enable_lifecycle_webhooks)
        )
        self._lifecycle_ready_notified: bool = False
        self._lifecycle_shutdown_notified: bool = False
        self._commit_info: CommitInfo | None = None
        self._v5_scheduler_tick: int = 0
        self._last_v5_prune_ts: float = 0.0

    def _compute_command_tree_hash(self) -> str:
        payload = [cmd.to_dict(self.tree) for cmd in self.tree.get_commands()]
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    async def sync_commands_if_needed(self, *, force: bool = False) -> list[app_commands.AppCommand]:
        """Sync global app commands only when definitions changed or sync is forced."""
        force_env = os.getenv("SYNC_COMMANDS_ON_STARTUP", "").strip() == "1"
        current_hash = self._compute_command_tree_hash()
        stored_hash = await self.db.run(self.db.get_meta, "command_tree_hash")
        if not force and not force_env and stored_hash == current_hash:
            logger.info("Slash command tree unchanged (%s); skipping global sync.", current_hash[:10])
            return []

        synced = await self.tree.sync()
        await self.db.run(self.db.set_meta, "command_tree_hash", current_hash)
        logger.info("Synced %d global slash commands (%s).", len(synced), current_hash[:10])
        return synced

    async def _send_error_webhook(
        self,
        cmd_name: str,
        guild_id: int | None,
        user_id: int | None,
        error: BaseException,
    ) -> None:
        webhook_url = safe_http_url(os.getenv("ERROR_WEBHOOK_URL", ""))
        if not webhook_url:
            return
        payload = {
            "embeds": [
                {
                    "title": f"⚠️ Unhandled Command Error: /{cmd_name}",
                    "description": f"```{type(error).__name__}: {str(error)[:1500]}```",
                    "color": 0xED4245,
                    "fields": [
                        {"name": "Guild ID", "value": f"`{guild_id}`", "inline": True},
                        {"name": "User ID", "value": f"`{user_id}`", "inline": True},
                    ],
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            ]
        }
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as sess:
                async with sess.post(webhook_url, json=payload):
                    pass
        except Exception:
            logger.debug("Error webhook delivery failed", exc_info=True)

    async def _on_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        original = getattr(error, "original", error)
        cmd_name = getattr(interaction.command, "qualified_name", "unknown")

        if isinstance(error, app_commands.CommandOnCooldown):
            msg = f"⏳ Please wait **{error.retry_after:.1f}s** before using `/{cmd_name}` again."
        elif isinstance(error, app_commands.MissingPermissions):
            msg = f"{em('failure', '❌')} You don't have the required server permissions to run this command."
        elif isinstance(error, app_commands.BotMissingPermissions):
            msg = f"{em('failure', '❌')} I'm missing required permissions to complete this action."
        elif isinstance(error, app_commands.CheckFailure):
            msg = f"{em('failure', '❌')} You are not authorized to run this command."
        else:
            guild_id = getattr(interaction.guild, "id", None)
            user_id = getattr(interaction.user, "id", None)
            logger.error(
                "Unhandled error in slash command /%s (guild=%s, user=%s): %s",
                cmd_name,
                guild_id,
                user_id,
                original,
                exc_info=original,
            )
            if safe_http_url(os.getenv("ERROR_WEBHOOK_URL", "")):
                task = asyncio.create_task(
                    self._send_error_webhook(cmd_name, guild_id, user_id, original)
                )
                self._background_tasks.add(task)
                task.add_done_callback(self._background_tasks.discard)
            msg = f"{em('failure', '❌')} Something went wrong while running that command. Please try again shortly."

        try:
            if interaction.response.is_done():
                await interaction.followup.send(msg, ephemeral=True)
            else:
                await interaction.response.send_message(msg, ephemeral=True)
        except discord.HTTPException:
            pass

    async def _resolve_commit_info(self) -> CommitInfo:
        if self._commit_info is None:
            info = await asyncio.to_thread(read_local_git_commit)
            if info.sha and not info.message and self._enable_lifecycle_webhooks:
                info = await enrich_commit_message(info)
            self._commit_info = info
        return self._commit_info

    async def _notify_lifecycle_startup(self) -> None:
        if self._lifecycle_ready_notified:
            return
        self._lifecycle_ready_notified = True
        if not self._enable_lifecycle_webhooks:
            return

        commit = await self._resolve_commit_info()
        previous_sha = await self.db.run(self.db.get_meta, META_LAST_COMMIT_SHA)
        previous_state = await self.db.run(self.db.get_meta, META_LAST_STATE)
        raw_shutdown_at = await self.db.run(self.db.get_meta, META_LAST_SHUTDOWN_AT)
        try:
            last_shutdown_at = float(raw_shutdown_at) if raw_shutdown_at else None
        except ValueError:
            last_shutdown_at = None

        event, note = classify_startup_event(
            previous_sha=previous_sha,
            current_sha=commit.sha,
            previous_state=previous_state,
            last_shutdown_at=last_shutdown_at,
        )

        if commit.sha:
            await self.db.run(self.db.set_meta, META_LAST_COMMIT_SHA, commit.sha)
        await self.db.run(self.db.set_meta, META_LAST_STATE, "running")

        webhook_url = safe_http_url(os.getenv("ERROR_WEBHOOK_URL", ""))
        if not webhook_url:
            return
        bot_name = getattr(getattr(self, "user", None), "display_name", None) or "Vector"
        bot_id = getattr(getattr(self, "user", None), "id", None)
        payload = build_lifecycle_webhook_payload(
            event=event,
            commit=commit,
            bot_name=bot_name,
            bot_id=bot_id,
            guild_count=len(self.guilds),
            previous_sha=previous_sha,
            note=note,
        )
        await send_lifecycle_webhook(webhook_url, payload)

    async def _notify_lifecycle_shutdown(self) -> None:
        if self._lifecycle_shutdown_notified or not self._lifecycle_ready_notified:
            return
        self._lifecycle_shutdown_notified = True
        if not self._enable_lifecycle_webhooks:
            return

        now_ts = time.time()
        try:
            await self.db.run(self.db.set_meta, META_LAST_STATE, "stopped")
            await self.db.run(self.db.set_meta, META_LAST_SHUTDOWN_AT, str(now_ts))
        except Exception:
            logger.debug("Could not persist shutdown lifecycle state", exc_info=True)

        webhook_url = safe_http_url(os.getenv("ERROR_WEBHOOK_URL", ""))
        if not webhook_url:
            return
        commit = await self._resolve_commit_info()
        bot_name = getattr(getattr(self, "user", None), "display_name", None) or "Vector"
        bot_id = getattr(getattr(self, "user", None), "id", None)
        payload = build_lifecycle_webhook_payload(
            event="shutdown",
            commit=commit,
            bot_name=bot_name,
            bot_id=bot_id,
            guild_count=len(self.guilds),
            uptime_seconds=time.monotonic() - self._started_at,
        )
        await send_lifecycle_webhook(webhook_url, payload)

    async def _handle_sigterm(self) -> None:
        logger.info("Received SIGTERM; shutting down gracefully.")
        await self.close()

    async def setup_hook(self) -> None:
        try:
            loop = asyncio.get_running_loop()
            if hasattr(signal, "SIGTERM"):
                loop.add_signal_handler(
                    signal.SIGTERM,
                    lambda: asyncio.create_task(self._handle_sigterm()),
                )
        except (NotImplementedError, RuntimeError, ValueError):
            pass

        await load_application_emojis(self)
        await self.license.startup_validate()

        cleaned = await asyncio.to_thread(cleanup_stale_audio_cache)
        if cleaned:
            logger.info("Cleaned %d stale temporary audio file(s) on startup.", cleaned)

        self.add_dynamic_items(
            VoteButton,
            SpamReportButton,
            UpdateDmOptOutButton,
            *TICKET_DYNAMIC_ITEMS,
            *TICKET_EXTRAS_DYNAMIC_ITEMS,
            *SUGGESTIONS_DYNAMIC_ITEMS,
            *SHIFT_AND_LOA_DYNAMIC_ITEMS,
            *STAFF_OPS_DYNAMIC_ITEMS,
            *MODERATION_DYNAMIC_ITEMS,
            *BAN_APPEAL_DYNAMIC_ITEMS,
        )
        self._register_app_commands()
        self.tree.on_error = self._on_app_command_error  # type: ignore[method-assign]

        if not self.status_loop.is_running():
            self.status_loop.start()
        if not self.erlc_logs_loop.is_running():
            self.erlc_logs_loop.start()
        if not self.panel_refresh_loop.is_running():
            self.panel_refresh_loop.start()
        if not self.v5_scheduler_loop.is_running():
            self.v5_scheduler_loop.start()
        if (
            self._enable_lifecycle_webhooks
            and resolve_status_webhook_url()
            and not self.live_status_webhook_loop.is_running()
        ):
            self.live_status_webhook_loop.change_interval(
                seconds=resolve_status_interval_seconds()
            )
            self.live_status_webhook_loop.start()
        if not self.license.is_disabled and not self.license_heartbeat_loop.is_running():
            self.license_heartbeat_loop.start()

        if self.dashboard is not None and os.getenv("DASHBOARD_ENABLED", "1").strip() != "0":
            try:
                await self.dashboard.start()
            except OSError as exc:
                logger.warning("Could not start bot dashboard web server: %s", exc)

        await self.sync_commands_if_needed()

    async def close(self) -> None:
        if self.live_status_webhook_loop.is_running():
            self.live_status_webhook_loop.cancel()
        try:
            await self._push_live_status_webhook(
                state="restarting",
                reason="Bot is shutting down or restarting gracefully.",
            )
        except Exception:
            logger.debug("Shutdown live status webhook update failed", exc_info=True)
        try:
            await self._notify_lifecycle_shutdown()
        except Exception:
            logger.debug("Shutdown lifecycle webhook failed", exc_info=True)
        if self.status_loop.is_running():
            self.status_loop.cancel()
        if self.erlc_logs_loop.is_running():
            self.erlc_logs_loop.cancel()
        if self.panel_refresh_loop.is_running():
            self.panel_refresh_loop.cancel()
        if self.v5_scheduler_loop.is_running():
            self.v5_scheduler_loop.cancel()
        if self.license_heartbeat_loop.is_running():
            self.license_heartbeat_loop.cancel()
        for task in list(self._feedback_sticky_debounce_tasks.values()):
            task.cancel()
        self._feedback_sticky_debounce_tasks.clear()
        for task in list(self._background_tasks):
            task.cancel()
        self._background_tasks.clear()
        if self.dashboard is not None:
            await self.dashboard.stop()
        await self.license.close()
        await self.music.close()
        await self.erlc.close()
        try:
            self.config_store.flush_json_snapshot()
        except Exception:
            logger.debug("Could not flush guilds.json snapshot on close", exc_info=True)
        self.db.close()
        await super().close()

    async def clear_stale_guild_commands_once(self) -> int:
        """One-time cleanup of legacy guild-scoped commands that duplicated globals."""
        if not self.guilds:
            return 0
        if await self.db.run(self.db.get_meta, "guild_commands_cleared_v1") == "1":
            return 0

        cleared = 0
        all_ok = True
        for guild in self.guilds:
            try:
                self.tree.clear_commands(guild=guild)
                await self.tree.sync(guild=guild)
                cleared += 1
            except discord.HTTPException as exc:
                all_ok = False
                logger.warning(
                    "Could not clear legacy guild-scoped commands for guild %s: %s",
                    guild.id,
                    exc,
                )
        if all_ok:
            await self.db.run(self.db.set_meta, "guild_commands_cleared_v1", "1")
            logger.info("Cleared legacy guild-scoped slash commands in %d guild(s).", cleared)
        return cleared

    async def on_ready(self) -> None:
        assert self.user is not None
        logger.info("Logged in as %s (%s)", self.user, self.user.id)
        await self.clear_stale_guild_commands_once()
        await self.license.heartbeat()
        await self.mod_scenes.cleanup_empty_scenes()
        pruned = await self.config_store.prune_soft_deleted_async()
        if pruned:
            logger.info("Pruned %d expired soft-deleted guild config(s).", len(pruned))
        await self._notify_lifecycle_startup()

    async def on_guild_remove(self, guild: discord.Guild) -> None:
        if await self.config_store.soft_delete_async(guild.id):
            logger.info(
                "Soft-deleted configuration for guild %s (recoverable for 7 days if re-invited).",
                guild.id,
            )
        if await self.license.handle_guild_remove(guild.id):
            logger.info(
                "Removed auto-generated license key for guild %s after bot removal (server not blacklisted).",
                guild.id,
            )

    def _resolve_owner_contact(self) -> tuple[int, str]:
        owner_name = (
            os.getenv("OWNER_CONTACT_NAME", "").strip() or DEFAULT_OWNER_CONTACT_NAME
        )
        if self.license.owner_ids:
            return min(self.license.owner_ids), owner_name
        app_owner = getattr(self, "owner_id", None)
        if isinstance(app_owner, int):
            return app_owner, owner_name
        return DEFAULT_OWNER_CONTACT_ID, owner_name

    def _build_guild_welcome_dm(
        self, guild: discord.Guild
    ) -> tuple[discord.Embed, discord.ui.View]:
        from erlc_bot.web_setup import build_setup_url

        setup_url = build_setup_url(guild.id)
        guild_name = getattr(guild, "name", "your server")
        bot_name = getattr(getattr(self, "user", None), "display_name", None) or "Vector"

        embed = discord.Embed(
            title=f"👋 Hello! Thanks for adding {bot_name} to {guild_name}!",
            description=(
                f"Here's a quick overview of what **{bot_name}** can do for your ER:LC server "
                "and how to get started."
            ),
            colour=resolve_embed_colour(self.config_store.get(guild.id)),
        )
        embed.add_field(
            name=f"{em('giftbox', '✨')} What This Bot Can Do",
            value=(
                "• **ER:LC Management:** Live auto-updating status cards, 3-tier staff permissions, in-game commands (`/command` or `;`), "
                "`/players`, `/serverinfo`, `/erlc` moderation, and live ER:LC log feeds.\n"
                "• **Session Hosting:** `/ssv` startup votes, `/ss` session starts, `/su reminder` reminders, and `/ssd` shutdowns with custom banners & co-hosts.\n"
                "• **Support Tickets & Dashboard:** Categorized ticket panels, HTML transcripts, and a web dashboard.\n"
                "• **Staff Management & Community:** Promotions (`/promote`), demotions (`/demote`), infractions (`/infraction`), "
                "staff feedback (`/staff`), auto-roles (`/autorole`), welcome messages, live stats channels, join-to-create Mod Scenes, "
                "and a multi-source VC music player (`/play`, `/playlist`)."
            ),
            inline=False,
        )
        embed.add_field(
            name="🚀 Quick Start Commands",
            value=(
                "1️⃣ **`/setup`** — Open the web setup page to connect ER:LC, pick roles/channels/panels, and automatically generate & activate your server's license key.\n"
                "2️⃣ **`/activate <key>`** — Optional if you already have a manual license key."
            ),
            inline=False,
        )
        embed.add_field(
            name="⚙️ Set Up & Activate Your Server",
            value=(
                f"Finish configuring **{guild_name}** on the web setup page to automatically generate "
                "a license key and activate the bot:\n"
                f"👉 **[Open the Setup Page]({setup_url})**"
            ),
            inline=False,
        )
        embed.set_footer(text=f"{bot_name} • Click the button below to open the setup page")

        view = discord.ui.View()
        view.add_item(
            discord.ui.Button(
                label="Open Setup Page",
                style=discord.ButtonStyle.link,
                url=setup_url,
                emoji="⚙️",
            )
        )
        return embed, view

    async def _send_guild_owner_welcome_dm(self, guild: discord.Guild) -> bool:
        owner: Any = getattr(guild, "owner", None)
        if owner is None:
            owner_id = getattr(guild, "owner_id", None)
            if isinstance(owner_id, int):
                try:
                    owner = await self.fetch_user(owner_id)
                except discord.HTTPException:
                    owner = None
        if owner is None or not hasattr(owner, "send"):
            return False

        embed, view = self._build_guild_welcome_dm(guild)
        try:
            await owner.send(embed=embed, view=view)
            logger.info(
                "Sent welcome DM to owner %s for guild %s (%s).",
                getattr(owner, "id", "unknown"),
                guild.id,
                getattr(guild, "name", ""),
            )
            return True
        except (discord.Forbidden, discord.HTTPException) as exc:
            logger.info(
                "Could not DM owner of guild %s (%s): %s",
                guild.id,
                getattr(guild, "name", ""),
                exc,
            )
            return False

    async def on_guild_join(self, guild: discord.Guild) -> None:
        if await self.config_store.restore_async(guild.id):
            logger.info("Restored previously saved configuration for guild %s.", guild.id)
        await self._send_guild_owner_welcome_dm(guild)

    async def on_member_join(self, member: discord.Member) -> None:
        guild = getattr(member, "guild", None)
        if guild is None:
            return
        config = self.config_store.get(guild.id)
        if config is None:
            return
        if (
            config.join_role_ids
            and self.license.check_guild_access(guild.id, feature="autoroles").allowed
        ):
            try:
                await handle_member_join_autoroles(member, config)
            except Exception:
                logger.warning(
                    "Failed assigning join auto-roles for member %s in guild %s",
                    getattr(member, "id", None),
                    guild.id,
                    exc_info=True,
                )
        if (
            config.welcome_channel_id
            and self.license.check_guild_access(guild.id, feature="welcome").allowed
        ):
            try:
                await handle_member_join_welcome(member, config)
            except Exception:
                logger.warning(
                    "Failed sending welcome embed for member %s in guild %s",
                    getattr(member, "id", None),
                    guild.id,
                    exc_info=True,
                )
        if (
            config.member_count_channel_id
            and self.license.check_guild_access(
                guild.id, feature="stats_channels"
            ).allowed
        ):
            try:
                await update_member_count_channel(guild, config)
            except Exception:
                logger.warning(
                    "Failed updating member count channel in guild %s",
                    guild.id,
                    exc_info=True,
                )

    async def on_member_remove(self, member: discord.Member) -> None:
        guild = getattr(member, "guild", None)
        if guild is None:
            return
        config = self.config_store.get(guild.id)
        if config is None:
            return
        if (
            config.member_count_channel_id
            and self.license.check_guild_access(
                guild.id, feature="stats_channels"
            ).allowed
        ):
            try:
                await update_member_count_channel(guild, config)
            except Exception:
                logger.warning(
                    "Failed updating member count channel in guild %s",
                    guild.id,
                    exc_info=True,
                )

    async def on_raw_reaction_add(
        self, payload: discord.RawReactionActionEvent
    ) -> None:
        guild_id = getattr(payload, "guild_id", None)
        if (
            isinstance(guild_id, int)
            and not isinstance(guild_id, bool)
            and not self.license.check_guild_access(
                guild_id, feature="autoroles"
            ).allowed
        ):
            return
        await handle_raw_reaction_role(self, payload, add=True)

    async def on_raw_reaction_remove(
        self, payload: discord.RawReactionActionEvent
    ) -> None:
        guild_id = getattr(payload, "guild_id", None)
        if (
            isinstance(guild_id, int)
            and not isinstance(guild_id, bool)
            and not self.license.check_guild_access(
                guild_id, feature="autoroles"
            ).allowed
        ):
            return
        await handle_raw_reaction_role(self, payload, add=False)

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        await self.music.handle_voice_state_update(member, before, after)
        guild = getattr(member, "guild", None)
        if guild is None or self.license.check_guild_access(guild.id, feature="mod_scenes").allowed:
            await self.mod_scenes.handle_voice_state_update(member, before, after)

    async def _safe_reply(
        self,
        message: discord.Message,
        content: str,
        *,
        delete_after: float | None = None,
    ) -> None:
        try:
            if delete_after is not None:
                await message.reply(content, delete_after=delete_after)
            else:
                await message.reply(content)
            return
        except discord.Forbidden:
            pass
        except discord.HTTPException as exc:
            logger.warning(
                "Failed to reply in channel %s (guild %s): %s (message=%r)",
                getattr(message.channel, "id", None),
                getattr(message.guild, "id", None),
                exc,
                content,
            )
            return

        # Replying requires Read Message History; fall back to a normal channel send.
        try:
            if delete_after is not None:
                await message.channel.send(content, delete_after=delete_after)
            else:
                await message.channel.send(content)
        except discord.HTTPException as exc:
            logger.warning(
                "Could not send message in channel %s (guild %s): %s (message=%r)",
                getattr(message.channel, "id", None),
                getattr(message.guild, "id", None),
                exc,
                content,
            )

    async def on_message(self, message: discord.Message) -> None:
        if message.guild is not None:
            cfg = self.config_store.get(message.guild.id)
            if (
                cfg is not None
                and cfg.feedback_panel_channel_id is not None
                and getattr(message.channel, "id", None) == cfg.feedback_panel_channel_id
                and message.guild.id not in self._feedback_sticky_posting
                and getattr(message, "id", None) != cfg.feedback_panel_message_id
            ):
                bot_user_id = getattr(getattr(self, "user", None), "id", None)
                is_own_panel = (
                    bot_user_id is not None
                    and getattr(message.author, "id", None) == bot_user_id
                    and any(
                        getattr(e, "title", None) == FEEDBACK_PANEL_TITLE
                        for e in (getattr(message, "embeds", None) or ())
                    )
                )
                if not is_own_panel:
                    await self._handle_sticky_feedback_trigger(
                        message.guild.id, cfg, channel=message.channel
                    )

        if message.author.bot or message.guild is None:
            return
        if not message.content.startswith(";"):
            return

        raw_command = message.content[1:].strip()
        if raw_command == "setup":
            await self._safe_reply(
                message,
                "DM setup has been replaced! Run `/setup` right in this server.",
                delete_after=15,
            )
            return

        command = normalize_erlc_command(raw_command)
        if command is None:
            await self._safe_reply(
                message, "Usage: `;h Your announcement here`", delete_after=10
            )
            return

        owner_override = is_bot_owner(message.author, self)
        decision = self.license.check_guild_access(message.guild.id, feature="erlc")
        if not owner_override and not decision.allowed:
            await self._safe_reply(message, decision.reason, delete_after=10)
            return

        config = self.config_store.get(message.guild.id)
        if not config or not config.has_credentials():
            await self._safe_reply(
                message,
                "This server is not configured yet. An admin can run `/setup`.",
                delete_after=10,
            )
            return

        if (
            not owner_override
            and config.command_channel_ids
            and message.channel.id not in config.command_channel_ids
        ):
            return

        allowed, denial_reason = can_run_erlc_command(
            message.author, config, command, bot=self
        )
        if not allowed:
            reply_text = (
                denial_reason
                if denial_reason and is_erlc_mod(message.author, config, bot=self)
                else "You are not authorized to run ER:LC commands."
            )
            await self._safe_reply(
                message,
                reply_text,
                delete_after=10,
            )
            return

        ok, error_message = await self.erlc.run_command(
            config.resolve_authorization(), config.server_key, command
        )
        if ok:
            self.license.record_usage(
                message.guild.id, "prefix:erlc", license_id=decision.license_id
            )
            try:
                await message.add_reaction("👍")
            except discord.HTTPException:
                pass
            await self._log_ingame_command(
                message.guild, config, message.author, command
            )
            self._schedule_command_cleanup(message)
        else:
            await self._safe_reply(message, error_message, delete_after=10)

    def _schedule_command_cleanup(self, message: discord.Message) -> None:
        task = asyncio.create_task(
            self._delete_command_message_after(message, self.command_delete_delay)
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _delete_command_message_after(
        self, message: discord.Message, delay: float
    ) -> None:
        if delay > 0:
            await asyncio.sleep(delay)
        try:
            await message.delete()
            return
        except discord.NotFound:
            return
        except discord.HTTPException:
            pass

        if self.user is not None:
            try:
                await message.remove_reaction("👍", self.user)
            except discord.HTTPException:
                pass

    def _resolve_log_channel(
        self, guild: discord.Guild, config: GuildConfig
    ) -> discord.TextChannel | None:
        return resolve_log_channel(self, guild, config)

    async def _log_ingame_command(
        self,
        guild: discord.Guild,
        config: GuildConfig,
        actor: discord.abc.User,
        command: str,
    ) -> None:
        await record_audit_event(
            self,
            guild.id,
            category="erlc",
            action="erlc.command",
            actor_id=actor.id,
            actor_name=str(actor),
            source="discord",
            target=command.split(None, 2)[1] if len(command.split()) >= 2 else None,
            summary=f"Executed in-game command `{command[:180]}`",
        )
        log_channel = self._resolve_log_channel(guild, config)
        if log_channel is None:
            return

        now = datetime.now(timezone.utc)
        ts = int(now.timestamp())
        safe_command = command.replace("`", "'")
        actor_mention = getattr(actor, "mention", f"<@{actor.id}>")
        actor_label = str(actor)

        embed = discord.Embed(
            title="🛡️ In-Game Command",
            colour=resolve_embed_colour(config),
            timestamp=now,
        )
        embed.add_field(
            name="User",
            value=f"{actor_mention} (`{actor_label}`)",
            inline=True,
        )
        embed.add_field(name="Command", value=f"`{safe_command}`", inline=True)
        embed.add_field(name="Timestamp", value=f"<t:{ts}:F> (<t:{ts}:R>)", inline=False)

        try:
            await log_channel.send(
                embed=embed,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException as exc:
            logger.warning(
                "Could not send command log to channel %s (guild %s): %s",
                config.log_channel_id,
                guild.id,
                exc,
            )

    def _resolve_status_channel(
        self, guild: discord.Guild, config: GuildConfig
    ) -> discord.TextChannel | None:
        channel_id = config.status_channel_id
        if not isinstance(channel_id, int):
            return None
        channel = guild.get_channel(channel_id)
        return channel if isinstance(channel, discord.TextChannel) else None

    @tasks.loop(seconds=STATUS_REFRESH_SECONDS)
    async def status_loop(self) -> None:
        sem = asyncio.Semaphore(STATUS_LOOP_CONCURRENCY)

        async def _run_one(guild_id: str, config: GuildConfig) -> None:
            async with sem:
                try:
                    logs_enabled = bool(
                        config.erlc_log_feeds
                        and (config.erlc_log_channel_id or config.log_channel_id)
                    )
                    if logs_enabled:
                        status_data, log_feeds = await self.erlc.fetch_server_bundle(
                            config.resolve_authorization(),
                            config.server_key,
                            feeds=list(config.erlc_log_feeds),
                        )
                        if status_data is not None:
                            await self.update_guild_status(
                                guild_id, config, prefetched_data=status_data
                            )
                            try:
                                gid_int = int(guild_id)
                            except ValueError:
                                return
                            self._last_batched_log_poll[gid_int] = time.monotonic()
                            try:
                                await poll_guild_erlc_logs(
                                    self,
                                    gid_int,
                                    config,
                                    prefetched_feeds=log_feeds,
                                )
                            except Exception:
                                logger.exception(
                                    "Failed processing batched ER:LC logs for guild %s",
                                    guild_id,
                                )
                            return
                    await self.update_guild_status(guild_id, config)
                except Exception:
                    logger.exception("Failed updating status panel for guild %s", guild_id)

        targets = [
            (guild_id, config)
            for guild_id, config in self.config_store.items()
            if config.status_channel_id
            and config.has_credentials()
            and self.license.check_guild_access(int(guild_id), feature="erlc").allowed
        ]
        if targets:
            await asyncio.gather(*(_run_one(gid, cfg) for gid, cfg in targets))

    @status_loop.before_loop
    async def _before_status_loop(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(seconds=ERLC_LOGS_POLL_SECONDS)
    async def erlc_logs_loop(self) -> None:
        sem = asyncio.Semaphore(ERLC_LOGS_CONCURRENCY)

        async def _poll_one(guild_id_str: str, config: GuildConfig) -> None:
            try:
                guild_id = int(guild_id_str)
            except ValueError:
                return
            last_batched = self._last_batched_log_poll.get(guild_id, 0.0)
            if last_batched and (time.monotonic() - last_batched) < ERLC_LOGS_POLL_SECONDS:
                return
            async with sem:
                try:
                    await poll_guild_erlc_logs(self, guild_id, config)
                except Exception:
                    logger.exception("Failed polling ER:LC logs for guild %s", guild_id)

        targets = [
            (gid, cfg)
            for gid, cfg in self.config_store.items()
            if cfg.erlc_log_feeds
            and cfg.has_credentials()
            and (cfg.erlc_log_channel_id or cfg.log_channel_id)
            and self.license.check_guild_access(int(gid), feature="erlc").allowed
        ]
        if targets:
            await asyncio.gather(*(_poll_one(gid, cfg) for gid, cfg in targets))

    @erlc_logs_loop.before_loop
    async def _before_erlc_logs_loop(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(seconds=PANEL_REFRESH_SECONDS)
    async def panel_refresh_loop(self) -> None:
        sem = asyncio.Semaphore(STATUS_LOOP_CONCURRENCY)

        async def _refresh_one(guild_id_str: str, config: GuildConfig) -> None:
            try:
                guild_id = int(guild_id_str)
            except ValueError:
                return
            async with sem:
                if config.ticket_panel_channel_id:
                    try:
                        await self.refresh_ticket_panel(guild_id, config, force=False)
                    except Exception:
                        logger.warning(
                            "Failed auto-updating ticket panel for guild %s",
                            guild_id,
                            exc_info=True,
                        )
                if config.feedback_panel_channel_id:
                    try:
                        await self.refresh_feedback_panel(guild_id, config, force=False)
                    except Exception:
                        logger.warning(
                            "Failed auto-updating staff feedback panel for guild %s",
                            guild_id,
                            exc_info=True,
                        )
                if (
                    config.ticket_auto_close_hours
                    and self.license.check_guild_access(guild_id, feature="tickets").allowed
                ):
                    guild_obj = self.get_guild(guild_id)
                    if guild_obj is not None:
                        try:
                            await check_stale_tickets_for_guild(self, guild_obj, config)
                        except Exception:
                            logger.warning(
                                "Failed checking stale tickets for guild %s",
                                guild_id,
                                exc_info=True,
                            )

        targets = [
            (gid, cfg)
            for gid, cfg in self.config_store.items()
            if cfg.ticket_panel_channel_id
            or cfg.feedback_panel_channel_id
            or cfg.ticket_auto_close_hours
        ]
        if targets:
            await asyncio.gather(*(_refresh_one(gid, cfg) for gid, cfg in targets))

    @panel_refresh_loop.before_loop
    async def _before_panel_refresh_loop(self) -> None:
        await self.wait_until_ready()

    async def on_guild_update(
        self, before: discord.Guild, after: discord.Guild
    ) -> None:
        if before.name == after.name and before.icon == after.icon:
            return
        config = self.config_store.get(after.id)
        if config is None:
            return
        if config.ticket_panel_channel_id:
            await self.refresh_ticket_panel(after.id, config)
        if config.feedback_panel_channel_id:
            await self.refresh_feedback_panel(after.id, config)

    async def _push_live_status_webhook(
        self,
        *,
        state: str = "online",
        reason: str | None = None,
    ) -> bool:
        """Create or edit the live bot status Discord webhook embed in place."""
        if not self._enable_lifecycle_webhooks:
            return False
        webhook_url = resolve_status_webhook_url()
        if not webhook_url:
            return False

        interval = resolve_status_interval_seconds()
        current_hash = webhook_url_hash(webhook_url)
        saved_hash = await self.db.run(self.db.get_meta, META_STATUS_WEBHOOK_URL_HASH)
        message_id: str | None = None
        if saved_hash == current_hash:
            saved_id = await self.db.run(self.db.get_meta, META_STATUS_WEBHOOK_MESSAGE_ID)
            if saved_id and saved_id.isdigit():
                message_id = saved_id

        latency_ms = (
            int(round(self.latency * 1000))
            if self.latency is not None and self.latency >= 0
            else None
        )
        member_count = sum(
            int(getattr(g, "member_count", 0) or 0) for g in self.guilds
        )
        active_voice = sum(
            1
            for p in getattr(self.music, "_players", {}).values()
            if getattr(p, "voice_client", None) is not None
            and getattr(p.voice_client, "is_connected", lambda: False)()
        )
        commit = self._commit_info or read_local_git_commit()
        bot_name = getattr(self.user, "display_name", None) or getattr(self.user, "name", None) or "Vector"

        effective_state = state
        if state == "online" and self.is_closed():
            effective_state = "offline"

        payload = build_live_status_webhook_payload(
            state=effective_state,
            bot_name=bot_name,
            guild_count=len(self.guilds),
            member_count=member_count,
            latency_ms=latency_ms,
            active_voice_players=active_voice,
            uptime_seconds=max(0.0, time.monotonic() - self._started_at),
            commit_sha=commit.sha,
            commit_url=commit.commit_url,
            interval_seconds=interval,
            reason=reason,
        )
        ok, returned_id = await upsert_status_webhook_message(
            webhook_url, payload, message_id=message_id
        )
        if ok and returned_id and (returned_id != message_id or saved_hash != current_hash):
            await self.db.run(self.db.set_meta, META_STATUS_WEBHOOK_MESSAGE_ID, returned_id)
            await self.db.run(self.db.set_meta, META_STATUS_WEBHOOK_URL_HASH, current_hash)
        return ok

    @tasks.loop(seconds=10)
    async def live_status_webhook_loop(self) -> None:
        try:
            await self._push_live_status_webhook(state="online")
        except Exception:
            logger.debug("Live status webhook tick failed", exc_info=True)

    @live_status_webhook_loop.before_loop
    async def before_live_status_webhook_loop(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(seconds=60)
    async def v5_scheduler_loop(self) -> None:
        try:
            await run_scheduled_ssu_tick(self)
        except Exception:
            logger.exception("Error during scheduled SSU tick")

        if self._v5_scheduler_tick % 15 == 0:
            try:
                await run_weekly_quota_digest_tick(self)
            except Exception:
                logger.exception("Error during weekly quota digest tick")
            try:
                await run_scheduled_backup_tick(self)
            except Exception:
                logger.exception("Error during scheduled SQLite backup tick")

        now_ts = time.time()
        if now_ts - self._last_v5_prune_ts >= 86400.0:
            self._last_v5_prune_ts = now_ts
            try:
                store = get_erlc_intel_store(self)
                await self.db.run(store.prune_old_history, 30)
                await self.db.run(store.prune_old_telemetry, 7)
                await self.db.run(get_audit_log_store(self).prune_old, 90)
            except Exception:
                logger.exception("Error pruning old ER:LC history/telemetry")

        self._v5_scheduler_tick += 1

    @v5_scheduler_loop.before_loop
    async def _before_v5_scheduler_loop(self) -> None:
        await self.wait_until_ready()

    @tasks.loop(seconds=LICENSE_HEARTBEAT_SECONDS)
    async def license_heartbeat_loop(self) -> None:
        try:
            await self.license.heartbeat()
        except Exception:
            logger.exception("Error during license heartbeat loop")

    @license_heartbeat_loop.before_loop
    async def _before_license_heartbeat_loop(self) -> None:
        await self.wait_until_ready()

    async def update_guild_status(
        self,
        guild_id: str,
        config: GuildConfig,
        *,
        prefetched_data: dict[str, Any] | None = None,
        allow_offline_fallback: bool = False,
    ) -> None:
        channel_id = config.status_channel_id
        if not isinstance(channel_id, int):
            return

        channel = self.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            return

        data = (
            prefetched_data
            if prefetched_data is not None
            else (
                await self.erlc.fetch_server_status(
                    config.resolve_authorization(), config.server_key
                )
                if config.has_credentials()
                else None
            )
        )
        is_live_data = data is not None
        if data is None:
            if not allow_offline_fallback:
                return
            data = {
                "Name": config.resolve_server_name(),
                "CurrentPlayers": 0,
                "MaxPlayers": 60,
                "JoinKey": config.session_join_key or "Unavailable",
            }

        join_key = config.resolve_join_key(data)
        if join_key and join_key != config.session_join_key:
            config.session_join_key = join_key
            try:
                await self.config_store.save_async(int(guild_id), sync_json=False)
            except ValueError:
                await self.config_store.save_async(sync_json=False)

        owner_name = await self.erlc.get_owner_name(data)
        view = ServerStatusView(
            data,
            owner_name,
            config,
            refresh_interval=STATUS_REFRESH_SECONDS,
        )

        status_updated = False
        if isinstance(config.status_message_id, int):
            try:
                partial_msg = channel.get_partial_message(config.status_message_id)
                await partial_msg.edit(view=view)
                status_updated = True
            except discord.NotFound:
                config.status_message_id = None
            except discord.HTTPException:
                logger.warning(
                    "Could not edit status message %s in guild %s",
                    config.status_message_id,
                    guild_id,
                    exc_info=True,
                )
                status_updated = True

        if not status_updated:
            try:
                sent = await channel.send(view=view)
            except discord.HTTPException:
                logger.exception("Could not send status panel for guild %s", guild_id)
            else:
                config.status_message_id = sent.id
                try:
                    await self.config_store.save_async(int(guild_id), sync_json=False)
                except ValueError:
                    await self.config_store.save_async(sync_json=False)

        guild_obj: discord.Guild | None = getattr(channel, "guild", None)
        if guild_obj is None:
            try:
                guild_obj = self.get_guild(int(guild_id))
            except ValueError:
                guild_obj = None
        if is_live_data and guild_obj is not None:
            try:
                await self.db.run(
                    get_erlc_intel_store(self).record_telemetry_from_server_data,
                    guild_obj.id,
                    data,
                )
            except Exception:
                logger.debug(
                    "Failed recording ER:LC telemetry for guild %s",
                    guild_id,
                    exc_info=True,
                )
            try:
                raw_players = data.get("Players")
                players_list = (
                    [p for p in raw_players if isinstance(p, dict)]
                    if isinstance(raw_players, list)
                    else None
                )
                await run_erlc_automation_tick(
                    self, guild_obj, config, data, players_list
                )
            except Exception:
                logger.debug(
                    "Failed running ER:LC automation tick for guild %s",
                    guild_id,
                    exc_info=True,
                )
        if guild_obj is not None and self.license.check_guild_access(
            guild_obj.id, feature="stats_channels"
        ).allowed:
            if config.join_code_channel_id:
                try:
                    await update_join_code_channel(guild_obj, config, join_key)
                except Exception:
                    logger.warning(
                        "Failed updating join code stats channel for guild %s",
                        guild_id,
                        exc_info=True,
                    )
            if config.member_count_channel_id:
                try:
                    await update_member_count_channel(guild_obj, config)
                except Exception:
                    logger.warning(
                        "Failed updating member count stats channel for guild %s",
                        guild_id,
                        exc_info=True,
                    )

    async def refresh_session_message(
        self,
        guild_id: int,
        config: GuildConfig,
        *,
        prefetched_data: dict[str, Any] | None = None,
    ) -> None:
        """Re-render the most recent session card (/ssv, /ss, /ssd) with updated config settings."""
        if not (
            isinstance(config.session_channel_id, int)
            and isinstance(config.session_message_id, int)
            and config.session_state in {"vote", "up", "ended"}
        ):
            return

        channel = self.get_channel(config.session_channel_id)
        if not isinstance(channel, discord.TextChannel):
            return

        data = prefetched_data
        if data is None and config.session_state == "up" and config.has_credentials():
            data = await self.erlc.fetch_server_status(
                config.resolve_authorization(), config.server_key, use_cache=True
            )

        view = SessionView(
            guild_id=guild_id,
            state=config.session_state,
            server_name=config.resolve_server_name(data),
            config=config,
            data=data,
            votes=len(config.vote_voters),
            threshold=config.vote_threshold,
            actor_id=config.session_opened_by_id,
            cohost_id=config.session_cohost_id,
        )
        try:
            partial_msg = channel.get_partial_message(config.session_message_id)
            await partial_msg.edit(view=view)
        except discord.NotFound:
            config.session_message_id = None
            await self.config_store.save_async(guild_id, sync_json=False)
        except discord.HTTPException:
            logger.debug(
                "Could not refresh session message %s in guild %s",
                config.session_message_id,
                guild_id,
                exc_info=True,
            )

    @staticmethod
    def _compute_panel_fingerprint(
        guild: discord.Guild, config: GuildConfig, kind: str
    ) -> str:
        icon_obj = getattr(guild, "icon", None)
        icon_url = str(getattr(icon_obj, "url", icon_obj or ""))
        guild_name = str(getattr(guild, "name", ""))
        if kind == "ticket":
            payload: Any = {
                "kind": "ticket",
                "name": guild_name,
                "icon": icon_url,
                "server_name": config.server_name,
                "channel": config.ticket_panel_channel_id,
                "message": config.ticket_panel_message_id,
                "banner": config.ticket_banner_url,
                "logo": config.ticket_logo_url,
                "categories": config.ticket_categories,
            }
        else:
            payload = {
                "kind": "feedback",
                "name": guild_name,
                "icon": icon_url,
                "server_name": config.server_name,
                "channel": config.feedback_panel_channel_id,
                "message": config.feedback_panel_message_id,
                "dest": config.feedback_channel_id,
            }
        encoded = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    async def refresh_ticket_panel(
        self, guild_id: int, config: GuildConfig, *, force: bool = True
    ) -> bool:
        """Post or update the auto-updating Ticket Support panel embed for a guild."""
        if not config.ticket_panel_channel_id:
            return False
        if not self.license.check_guild_access(guild_id, feature="tickets").allowed:
            return False
        guild = self.get_guild(guild_id)
        if guild is None:
            return False
        fp = self._compute_panel_fingerprint(guild, config, "ticket")
        if (
            not force
            and config.ticket_panel_message_id is not None
            and self._panel_fingerprints.get((guild_id, "ticket")) == fp
        ):
            return False
        prev_msg_id = config.ticket_panel_message_id
        try:
            msg = await post_or_update_ticket_panel(guild, config)
        except discord.HTTPException as exc:
            logger.warning(
                "Could not refresh Ticket Support panel for guild %s: %s",
                guild_id,
                exc,
            )
            return False
        if config.ticket_panel_message_id != prev_msg_id:
            await self.config_store.save_async(guild_id)
        if msg is not None:
            self._panel_fingerprints[(guild_id, "ticket")] = self._compute_panel_fingerprint(
                guild, config, "ticket"
            )
        return msg is not None

    async def refresh_feedback_panel(
        self, guild_id: int, config: GuildConfig, *, force: bool = True
    ) -> bool:
        """Post or update the auto-updating Staff Feedback panel embed for a guild."""
        if not config.feedback_panel_channel_id:
            return False
        if not self.license.check_guild_access(guild_id, feature="feedback").allowed:
            return False
        guild = self.get_guild(guild_id)
        if guild is None:
            return False
        fp = self._compute_panel_fingerprint(guild, config, "feedback")
        if (
            not force
            and config.feedback_panel_message_id is not None
            and self._panel_fingerprints.get((guild_id, "feedback")) == fp
        ):
            return False
        prev_msg_id = config.feedback_panel_message_id
        try:
            msg = await post_or_update_feedback_panel(guild, config)
        except discord.HTTPException as exc:
            logger.warning(
                "Could not refresh Staff Feedback panel for guild %s: %s",
                guild_id,
                exc,
            )
            return False
        if config.feedback_panel_message_id != prev_msg_id:
            await self.config_store.save_async(guild_id)
        if msg is not None:
            self._panel_fingerprints[(guild_id, "feedback")] = self._compute_panel_fingerprint(
                guild, config, "feedback"
            )
        return msg is not None

    async def _handle_sticky_feedback_trigger(
        self,
        guild_id: int,
        config: GuildConfig,
        *,
        channel: discord.abc.Messageable | None = None,
    ) -> None:
        """Repost sticky feedback panel immediately when quiet, or coalesce rapid bursts."""
        window = max(0.0, float(self.feedback_sticky_debounce_seconds))
        now = time.monotonic()
        last_post = self._feedback_sticky_last_post.get(guild_id, 0.0)
        elapsed = now - last_post if last_post > 0 else window

        if window <= 0 or elapsed >= window:
            pending = self._feedback_sticky_debounce_tasks.pop(guild_id, None)
            if pending is not None and not pending.done():
                pending.cancel()
            await self.repost_sticky_feedback_panel(guild_id, config, channel=channel)
            return

        # Within cooldown window: coalesce rapid message bursts into one delayed repost.
        existing = self._feedback_sticky_debounce_tasks.get(guild_id)
        if existing is not None and not existing.done():
            return

        delay = max(0.05, window - elapsed)

        async def _delayed_repost() -> None:
            try:
                await asyncio.sleep(delay)
                await self.repost_sticky_feedback_panel(guild_id, channel=channel)
            except asyncio.CancelledError:
                return
            finally:
                if self._feedback_sticky_debounce_tasks.get(guild_id) is asyncio.current_task():
                    self._feedback_sticky_debounce_tasks.pop(guild_id, None)

        task = asyncio.create_task(_delayed_repost())
        self._feedback_sticky_debounce_tasks[guild_id] = task

    async def repost_sticky_feedback_panel(
        self,
        guild_id: int,
        config: GuildConfig | None = None,
        *,
        channel: discord.abc.Messageable | None = None,
    ) -> discord.Message | None:
        """Keep the Staff Feedback embed as the most recent message in its channel."""
        cfg = config if config is not None else self.config_store.get(guild_id)
        if cfg is None or not cfg.feedback_panel_channel_id:
            return None
        if not self.license.check_guild_access(guild_id, feature="feedback").allowed:
            return None
        guild = self.get_guild(guild_id)
        if guild is None:
            return None

        lock = self._feedback_sticky_locks[guild_id]
        async with lock:
            latest_cfg = self.config_store.get(guild_id) or cfg
            if not latest_cfg.feedback_panel_channel_id:
                return None
            self._feedback_sticky_posting.add(guild_id)
            try:
                msg = await sticky_repost_feedback_panel(
                    guild, latest_cfg, channel=channel
                )
            except discord.HTTPException as exc:
                logger.warning(
                    "Sticky Staff Feedback panel repost failed for guild %s: %s",
                    guild_id,
                    exc,
                )
                return None
            finally:
                self._feedback_sticky_posting.discard(guild_id)
                self._feedback_sticky_last_post[guild_id] = time.monotonic()
            if msg is not None:
                await self.config_store.save_async(guild_id, sync_json=False)
            return msg

    async def refresh_guild_embeds(
        self,
        guild_id: int,
        config: GuildConfig,
        *,
        include_panels: bool = True,
    ) -> None:
        """Immediately refresh live status, session, ticket, and feedback embeds after config edits."""
        prefetched: dict[str, Any] | None = None
        if config.has_credentials():
            try:
                prefetched = await self.erlc.fetch_server_status(
                    config.resolve_authorization(), config.server_key, use_cache=True
                )
            except Exception:
                prefetched = None

        if config.status_channel_id:
            await self.update_guild_status(
                str(guild_id),
                config,
                prefetched_data=prefetched,
                allow_offline_fallback=True,
            )
        await self.refresh_session_message(
            guild_id, config, prefetched_data=prefetched
        )
        if include_panels:
            if config.ticket_panel_channel_id:
                await self.refresh_ticket_panel(guild_id, config, force=True)
            if config.feedback_panel_channel_id:
                await self.refresh_feedback_panel(guild_id, config, force=True)

    async def handle_vote_interaction(
        self, interaction: discord.Interaction, guild_id: int
    ) -> None:
        if interaction.guild is None or interaction.guild.id != guild_id:
            await interaction.response.send_message(
                "This vote button belongs to another server.", ephemeral=True
            )
            return

        config = self.config_store.get(guild_id)
        if not config or config.session_state != "vote":
            await interaction.response.send_message(
                "This session vote is no longer active.", ephemeral=True
            )
            return

        async with self.session_locks[guild_id]:
            user_id = interaction.user.id
            if user_id in config.vote_voters:
                config.vote_voters.remove(user_id)
                voted = False
            else:
                config.vote_voters.append(user_id)
                voted = True

            vote_count = len(config.vote_voters)
            threshold = config.vote_threshold
            server_name = config.resolve_server_name()

            if vote_count >= threshold:
                data = await self.erlc.fetch_server_status(
                    config.resolve_authorization(), config.server_key, use_cache=False
                )
                if data is not None:
                    server_name = config.resolve_server_name(data)
                    config.session_state = "up"
                    config.session_server_name = server_name
                    join_key = config.resolve_join_key(data)
                    if join_key:
                        config.session_join_key = join_key
                    voters_snapshot = list(config.vote_voters)
                    config.vote_voters.clear()
                    await self.config_store.save_async(guild_id, sync_json=False)
                    try:
                        await self.db.run(
                            self.db.record_session_event,
                            guild_id,
                            "start",
                            config.session_opened_by_id or interaction.user.id,
                            cohost_id=config.session_cohost_id,
                        )
                    except Exception:
                        logger.debug("Could not record session start event", exc_info=True)

                    open_view = SessionView(
                        guild_id=guild_id,
                        state="up",
                        server_name=server_name,
                        config=config,
                        data=data,
                        actor_id=config.session_opened_by_id,
                        cohost_id=config.session_cohost_id,
                    )
                    await interaction.response.edit_message(view=open_view)

                    target_channel = (
                        self._resolve_status_channel(interaction.guild, config)
                        or interaction.channel
                    )
                    if target_channel is not None and voters_snapshot:
                        mentions = " ".join(f"<@{uid}>" for uid in voters_snapshot[:threshold])
                        try:
                            await target_channel.send(  # type: ignore[union-attr]
                                f"🟢 **Session is now open!** {mentions}",
                                delete_after=8,
                            )
                        except discord.HTTPException:
                            pass
                    await self.update_guild_status(str(guild_id), config, prefetched_data=data)
                    return

            await self.config_store.save_async(guild_id, sync_json=False)
            vote_view = SessionView(
                guild_id=guild_id,
                state="vote",
                server_name=server_name,
                config=config,
                votes=vote_count,
                threshold=threshold,
                actor_id=config.session_opened_by_id,
                cohost_id=config.session_cohost_id,
            )
            await interaction.response.edit_message(view=vote_view)
            await interaction.followup.send(
                f"{em('thumbsup', '✅')} Vote recorded!" if voted else "Vote removed.",
                ephemeral=True,
            )

    def _register_app_commands(self) -> None:
        if self._commands_registered:
            return
        self._commands_registered = True
        register_admin_commands(self)
        register_session_commands(self)
        register_erlc_commands(self)
        register_music_commands(self)
        register_staff_management_commands(self)
        self.tree.add_command(build_staff_group(self))
        self.tree.add_command(build_shift_group(self))
        self.tree.add_command(build_loa_group(self))
        self.tree.add_command(build_ticket_group(self))
        self.tree.add_command(build_escalate_command(self))
        self.tree.add_command(build_autorole_group(self))
        register_staff_apps_commands(self)
        register_suggestions_commands(self)
        register_moderation_commands(self)


def main() -> None:
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        logger.error("DISCORD_TOKEN must be set in .env; aborting startup.")
        sys.exit(EXIT_CODE_FATAL_CONFIG)
    bot = ErlcBot()
    try:
        bot.run(token, log_handler=None)
    except discord.PrivilegedIntentsRequired:
        logger.error(
            "Discord rejected privileged intents. Enable the required Privileged Gateway "
            "Intents in the Discord Developer Portal (or set DISCORD_MEMBERS_INTENT=0 in .env); "
            "aborting without restart."
        )
        sys.exit(EXIT_CODE_FATAL_CONFIG)
    except discord.LoginFailure:
        logger.error(
            "Discord rejected DISCORD_TOKEN (401 Unauthorized). Update DISCORD_TOKEN in .env; "
            "aborting without restart."
        )
        sys.exit(EXIT_CODE_FATAL_CONFIG)
    except LicenseValidationError as exc:
        logger.error("%s Aborting without restart.", exc)
        sys.exit(EXIT_CODE_FATAL_CONFIG)


if __name__ == "__main__":
    main()
