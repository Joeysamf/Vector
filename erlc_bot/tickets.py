from __future__ import annotations

import asyncio
import logging
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands, ui

from erlc_bot.config import DEFAULT_EMBED_ACCENT_COLOUR, GuildConfig, resolve_embed_colour
from erlc_bot.emojis import btn_emoji, em
from erlc_bot.permissions import is_erlc_mod, is_mod_manager
from erlc_bot.transcripts import build_transcript_url
from erlc_bot.utils import is_bot_owner, is_valid_http_url, resolve_log_channel

if TYPE_CHECKING:
    from erlc_bot.main import ErlcBot

logger = logging.getLogger(__name__)

TICKET_ACCENT_COLOUR = DEFAULT_EMBED_ACCENT_COLOUR

_TICKET_OWNER_RE = re.compile(r"ticket_owner:(?P<owner_id>\d+)")
_TICKET_CATEGORY_RE = re.compile(r"category:(?P<category>[a-z0-9_-]+)")
_CHANNEL_SANITIZE_RE = re.compile(r"[^a-z0-9]+")

_TICKET_CREATION_LOCKS: dict[tuple[int, int], asyncio.Lock] = defaultdict(asyncio.Lock)


@dataclass(frozen=True)
class TicketCategoryInfo:
    key: str
    short_slug: str
    label: str
    emoji: str
    description: str
    select_description: str


TICKET_CATEGORIES: dict[str, TicketCategoryInfo] = {
    "general": TicketCategoryInfo(
        key="general",
        short_slug="general",
        label="General Support",
        emoji="🏠",
        description=(
            "For in-game issues, general questions, or Discord help, "
            "and to **report players or members**."
        ),
        select_description="In-game issues, general questions, Discord help, or reports",
    ),
    "internal_affairs": TicketCategoryInfo(
        key="internal_affairs",
        short_slug="ia",
        label="Internal Affairs Support",
        emoji="🔨",
        description="For staff reports, inquiries in-game when a higher rank is needed.",
        select_description="Staff reports or inquiries requiring a higher rank",
    ),
    "executive": TicketCategoryInfo(
        key="executive",
        short_slug="exec",
        label="Executive Support",
        emoji="🛒",
        description=(
            "For store issues, senior high rank + report, purchases, perks, or affiliations. "
            "**Include** order info, usernames, and proof. Refunds and perks are reviewed "
            "**case-by-case** by SHR's."
        ),
        select_description="Store issues, SHR+ reports, purchases, perks, or affiliations",
    ),
}


_TICKET_CATEGORY_APP_EMOJIS: dict[str, str] = {
    "general": "headset",
    "executive": "partnership",
}


def get_guild_ticket_categories(
    config: GuildConfig | None,
) -> dict[str, TicketCategoryInfo]:
    """Return custom ticket categories configured for a guild, or the 3 defaults."""
    if config is not None and config.ticket_categories:
        custom: dict[str, TicketCategoryInfo] = {}
        for entry in config.ticket_categories:
            if not isinstance(entry, dict):
                continue
            raw_key = str(entry.get("key") or "").strip().lower()
            label = str(entry.get("label") or "").strip()
            if not raw_key or not label or raw_key in custom:
                continue
            raw_slug = str(entry.get("short_slug") or "").strip()
            short_slug = (
                sanitize_username(raw_slug, fallback="support")[:16]
                if raw_slug
                else sanitize_username(raw_key, fallback="support")[:16]
            )
            emoji = str(entry.get("emoji") or "").strip() or "🎫"
            description = (
                str(entry.get("description") or "").strip()
                or f"Open a **{label}** ticket."
            )
            select_desc = (
                str(entry.get("select_description") or "").strip() or description
            )[:100]
            custom[raw_key] = TicketCategoryInfo(
                key=raw_key,
                short_slug=short_slug,
                label=label[:100],
                emoji=emoji,
                description=description,
                select_description=select_desc,
            )
        if custom:
            return custom
    return dict(TICKET_CATEGORIES)


def _category_discord_emoji(category: TicketCategoryInfo) -> str:
    default_cat = TICKET_CATEGORIES.get(category.key)
    app_name = _TICKET_CATEGORY_APP_EMOJIS.get(category.key)
    if app_name and default_cat is not None and category.emoji == default_cat.emoji:
        return em(app_name, category.emoji)
    return category.emoji


def _category_select_emoji(category: TicketCategoryInfo) -> discord.PartialEmoji | str:
    default_cat = TICKET_CATEGORIES.get(category.key)
    app_name = _TICKET_CATEGORY_APP_EMOJIS.get(category.key)
    if app_name and default_cat is not None and category.emoji == default_cat.emoji:
        return btn_emoji(app_name, category.emoji)
    return category.emoji


def sanitize_username(username: str, fallback: str = "user") -> str:
    """Convert a Discord username into a safe lowercase channel-name segment."""
    cleaned = _CHANNEL_SANITIZE_RE.sub("-", username.lower()).strip("-")
    if not cleaned:
        cleaned = _CHANNEL_SANITIZE_RE.sub("-", fallback.lower()).strip("-") or "user"
    return cleaned[:48].rstrip("-") or "user"


def build_ticket_channel_name(
    category_key: str,
    user: discord.abc.User,
    config: GuildConfig | None = None,
) -> str:
    categories = get_guild_ticket_categories(config)
    category = categories.get(category_key)
    short = category.short_slug if category else sanitize_username(category_key, "support")
    raw_name = getattr(user, "name", None) or getattr(user, "display_name", None) or str(user.id)
    user_slug = sanitize_username(str(raw_name), fallback=str(user.id))
    return f"ticket-{short}-{user_slug}"[:100]


def format_ticket_topic(owner_id: int, category_key: str) -> str:
    return f"ticket_owner:{owner_id} | category:{category_key}"


def parse_ticket_topic(topic: str | None) -> tuple[int, str] | None:
    """Parse ``(owner_id, category_key)`` from a ticket channel topic, or return ``None``."""
    if not topic:
        return None
    owner_match = _TICKET_OWNER_RE.search(topic)
    if owner_match is None:
        return None
    owner_id = int(owner_match.group("owner_id"))
    cat_match = _TICKET_CATEGORY_RE.search(topic)
    category_key = cat_match.group("category") if cat_match else "general"
    return (owner_id, category_key)


def find_existing_ticket_channel(
    guild: discord.Guild,
    user_id: int,
    *,
    category_key: str | None = None,
) -> discord.TextChannel | None:
    """Return an existing open ticket channel owned by ``user_id`` (optionally scoped to category)."""
    text_channels = getattr(guild, "text_channels", None) or []
    for channel in text_channels:
        parsed = parse_ticket_topic(getattr(channel, "topic", None))
        if parsed is not None and parsed[0] == user_id:
            if category_key is None or parsed[1] == category_key:
                return channel
    return None


def _get_category_ticket_role_ids(
    config: GuildConfig | None, category_key: str
) -> list[int]:
    """Return the configured role IDs specific to ``category_key``, if any."""
    if config is None:
        return []
    getter = getattr(config, "ticket_roles_for_category", None)
    if callable(getter):
        roles = getter(category_key)
        if isinstance(roles, list):
            return [rid for rid in roles if isinstance(rid, int) and not isinstance(rid, bool)]
    attr_map = {
        "general": "ticket_general_role_ids",
        "internal_affairs": "ticket_ia_role_ids",
        "executive": "ticket_executive_role_ids",
    }
    attr = attr_map.get(category_key)
    raw = getattr(config, attr, None) if attr else None
    if isinstance(raw, list):
        return [rid for rid in raw if isinstance(rid, int) and not isinstance(rid, bool)]
    return []


def _is_staff_authorized(
    member: discord.abc.User,
    config: GuildConfig | None,
    category_key: str | None = None,
    bot: Any = None,
) -> bool:
    if is_mod_manager(member, config, bot=bot):
        return True
    if not isinstance(member, discord.Member):
        return False
    if config is not None and category_key is not None:
        cat_roles = _get_category_ticket_role_ids(config, category_key)
        if cat_roles:
            return any(role.id in cat_roles for role in member.roles)
    if config is not None:
        return is_erlc_mod(member, config, bot=bot) or config.is_authorized(member)
    return False


def _can_post_ticket_panel(
    member: discord.abc.User,
    config: GuildConfig | None,
    bot: Any = None,
) -> bool:
    """Mod Managers (or legacy staff when no Mod Manager roles/users are configured) may post panels."""
    if is_mod_manager(member, config, bot=bot):
        return True
    if (
        config is not None
        and not config.mod_manager_role_ids
        and not config.mod_manager_user_ids
    ):
        return _is_staff_authorized(member, config, bot=bot)
    return False


def _resolve_server_name(
    config: GuildConfig | None,
    guild: discord.Guild | None,
    override: str | None = None,
) -> str:
    if override and override.strip():
        return override.strip()
    cfg_name = getattr(config, "server_name", None) if config is not None else None
    if isinstance(cfg_name, str) and cfg_name.strip():
        return cfg_name.strip()
    guild_name = getattr(guild, "name", None) if guild is not None else None
    if isinstance(guild_name, str) and guild_name.strip():
        return guild_name.strip()
    return "Support"


def _resolve_server_icon(
    config: GuildConfig | None,
    guild: discord.Guild | None,
    override: str | None = None,
) -> str | None:
    if is_valid_http_url(override):
        return str(override).strip()
    guild_icon = getattr(guild, "icon", None) if guild is not None else None
    guild_icon_url = getattr(guild_icon, "url", None) if guild_icon is not None else None
    if isinstance(guild_icon_url, str) and is_valid_http_url(guild_icon_url):
        return guild_icon_url.strip()
    cfg_icon = getattr(config, "game_icon_url", None) if config is not None else None
    if isinstance(cfg_icon, str) and is_valid_http_url(cfg_icon):
        return cfg_icon.strip()
    return None


def _resolve_ticket_category(
    guild: discord.Guild,
    config: GuildConfig | None,
    fallback_channel: Any,
    category_key: str = "general",
) -> discord.CategoryChannel | None:
    category_id: int | None = None
    if config is not None:
        resolver = getattr(config, "ticket_category_id_for", None)
        if callable(resolver):
            category_id = resolver(category_key)
        else:
            category_id = getattr(config, "ticket_category_id", None)
    if isinstance(category_id, int) and hasattr(guild, "get_channel"):
        configured = guild.get_channel(category_id)
        if configured is not None and (
            isinstance(configured, discord.CategoryChannel)
            or getattr(configured, "type", None) == discord.ChannelType.category
        ):
            return configured  # type: ignore[return-value]
    fallback = getattr(fallback_channel, "category", None)
    if fallback is not None and (
        isinstance(fallback, discord.CategoryChannel)
        or getattr(fallback, "type", None) == discord.ChannelType.category
    ):
        return fallback  # type: ignore[return-value]
    return None


def build_ticket_overwrites(
    guild: discord.Guild,
    creator: discord.abc.User,
    config: GuildConfig | None,
    category_key: str = "general",
) -> dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite]:
    """Build channel permission overwrites for a private support ticket."""
    overwrites: dict[discord.Role | discord.Member | discord.Object, discord.PermissionOverwrite] = {}

    default_role = getattr(guild, "default_role", None)
    if default_role is not None:
        overwrites[default_role] = discord.PermissionOverwrite(view_channel=False)

    overwrites[creator] = discord.PermissionOverwrite(  # type: ignore[index]
        view_channel=True,
        send_messages=True,
        read_message_history=True,
        attach_files=True,
    )

    bot_member = getattr(guild, "me", None)
    if bot_member is not None:
        overwrites[bot_member] = discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            manage_channels=True,
            manage_messages=True,
        )

    # Use category-specific ticket roles if configured; otherwise fall back to general staff roles
    category_role_ids = _get_category_ticket_role_ids(config, category_key)
    if category_role_ids:
        staff_role_ids: list[int] = list(dict.fromkeys(category_role_ids))
    elif config is not None:
        combined: list[int] = []
        for attr in ("allowed_role_ids", "admin_role_ids", "mod_manager_role_ids"):
            raw = getattr(config, attr, None)
            if isinstance(raw, list):
                combined.extend(
                    rid for rid in raw if isinstance(rid, int) and not isinstance(rid, bool)
                )
        staff_role_ids = list(dict.fromkeys(combined))
    else:
        staff_role_ids = []
    if staff_role_ids and hasattr(guild, "get_role"):
        for role_id in staff_role_ids:
            role = guild.get_role(role_id)
            if role is not None:
                overwrites[role] = discord.PermissionOverwrite(
                    view_channel=True,
                    send_messages=True,
                    read_message_history=True,
                )

    return overwrites


def build_ticket_welcome_embed(
    *,
    user: discord.abc.User,
    category: TicketCategoryInfo,
    server_name: str,
    icon_url: str | None = None,
    roblox_username: str | None = None,
    subject: str | None = None,
    details: str | None = None,
    config: GuildConfig | None = None,
) -> discord.Embed:
    extra_hint = (
        "\n\nPlease include your **order info, usernames, and proof** so Senior High Ranks can review your request."
        if category.key == "executive"
        else ""
    )
    embed = discord.Embed(
        title=f"{category.emoji} {category.label}",
        description=(
            f"Welcome {user.mention}! Thank you for contacting **{server_name}** support.\n"
            f"Please describe your issue in detail and a staff member will assist you shortly.{extra_hint}"
        ),
        colour=resolve_embed_colour(config, TICKET_ACCENT_COLOUR),
        timestamp=datetime.now(timezone.utc),
    )
    if icon_url and is_valid_http_url(icon_url):
        embed.set_author(name=server_name, icon_url=icon_url)
    else:
        embed.set_author(name=server_name)

    embed.add_field(name="Opened By", value=user.mention, inline=True)
    embed.add_field(name="Category", value=f"{category.emoji} {category.label}", inline=True)
    embed.add_field(name="Status", value="Open (Unclaimed)", inline=True)

    if roblox_username and roblox_username.strip():
        embed.add_field(
            name="Roblox Username",
            value=f"`{roblox_username.strip()[:100]}`",
            inline=True,
        )
    if subject and subject.strip():
        embed.add_field(
            name="Subject",
            value=subject.strip()[:256],
            inline=False,
        )
    if details and details.strip():
        embed.add_field(
            name="Details",
            value=details.strip()[:1024],
            inline=False,
        )

    embed.set_footer(text=f"{server_name} Support")
    return embed


async def create_ticket_for_interaction(
    bot: ErlcBot,
    interaction: discord.Interaction,
    guild_id: int,
    category_key: str,
    *,
    roblox_username: str | None = None,
    subject: str | None = None,
    details: str | None = None,
) -> None:
    if interaction.guild is None or interaction.guild.id != guild_id:
        await interaction.response.send_message(
            "This ticket panel belongs to another server.",
            ephemeral=True,
        )
        return

    config = bot.config_store.get(guild_id)
    categories = get_guild_ticket_categories(config)
    category = categories.get(category_key)
    if category is None:
        await interaction.response.send_message(
            "Unknown ticket category selected. Please try again.",
            ephemeral=True,
        )
        return

    db = getattr(bot, "db", None)
    if db is not None and not is_bot_owner(interaction.user, bot):
        bl_entry = await db.run(db.get_ticket_blacklist_entry, guild_id, interaction.user.id)
        if bl_entry is not None:
            reason_note = f" Reason: {bl_entry['reason']}" if bl_entry.get("reason") else ""
            await interaction.response.send_message(
                f"{em('failure', '❌')} You are currently blacklisted from opening support tickets in this server.{reason_note}",
                ephemeral=True,
            )
            return

    await interaction.response.defer(ephemeral=True, thinking=True)

    guild = interaction.guild
    user = interaction.user
    lock = _TICKET_CREATION_LOCKS[(guild.id, user.id)]

    async with lock:
        config = bot.config_store.get(guild.id)
        per_category = bool(getattr(config, "ticket_per_category_limit", False))
        existing = find_existing_ticket_channel(
            guild,
            user.id,
            category_key=category.key if per_category else None,
        )
        if existing is not None:
            scope = f" **{category.label}**" if per_category else ""
            await interaction.edit_original_response(
                content=(
                    f"You already have an open{scope} ticket: {existing.mention}. "
                    "Please use your existing ticket channel."
                )
            )
            return

        target_category = _resolve_ticket_category(
            guild, config, interaction.channel, category.key
        )
        channel_name = build_ticket_channel_name(category.key, user, config=config)
        topic = format_ticket_topic(user.id, category.key)
        overwrites = build_ticket_overwrites(guild, user, config, category_key=category.key)

        try:
            ticket_channel = await guild.create_text_channel(
                name=channel_name,
                category=target_category,
                topic=topic,
                overwrites=overwrites,
                reason=f"Support ticket ({category.label}) opened by {user} ({user.id})",
            )
        except discord.Forbidden:
            await interaction.edit_original_response(
                content=(
                    "I don't have permission to create a ticket channel. "
                    "Please ask an administrator to grant me **Manage Channels**."
                )
            )
            return
        except discord.HTTPException as exc:
            logger.warning(
                "Failed to create ticket channel in guild %s for user %s: %s",
                guild.id,
                user.id,
                exc,
            )
            await interaction.edit_original_response(
                content="Could not create your ticket channel right now. Please try again shortly."
            )
            return

        server_name = _resolve_server_name(config, guild)
        icon_url = _resolve_server_icon(config, guild)
        welcome_embed = build_ticket_welcome_embed(
            user=user,
            category=category,
            server_name=server_name,
            icon_url=icon_url,
            roblox_username=roblox_username,
            subject=subject,
            details=details,
            config=config,
        )
        controls = TicketControlsView(guild_id=guild.id)

        ping_role_ids = _get_category_ticket_role_ids(config, category.key)
        if ping_role_ids:
            role_pings = " ".join(f"<@&{rid}>" for rid in ping_role_ids)
            welcome_content = (
                f"{user.mention} {role_pings} — your **{category.label}** ticket is now open."
            )
            allowed_mentions = discord.AllowedMentions(
                users=True,
                roles=[discord.Object(id=rid) for rid in ping_role_ids],
            )
        else:
            welcome_content = f"{user.mention} — your **{category.label}** ticket is now open."
            allowed_mentions = discord.AllowedMentions(users=True, roles=False)

        try:
            await ticket_channel.send(
                content=welcome_content,
                embed=welcome_embed,
                view=controls,
                allowed_mentions=allowed_mentions,
            )
        except discord.HTTPException as exc:
            logger.warning(
                "Created ticket channel %s in guild %s but failed to post welcome message: %s",
                getattr(ticket_channel, "id", None),
                guild.id,
                exc,
            )

        await interaction.edit_original_response(
            content=f"{em('checkmark', '✅')} Your **{category.label}** ticket has been created: {ticket_channel.mention}"
        )
        from erlc_bot.audit_log import record_audit_event
        from erlc_bot.web_push import schedule_push_event

        await record_audit_event(
            bot,
            guild.id,
            category="tickets",
            action="ticket.open",
            actor_id=user.id,
            actor_name=str(user),
            source="discord",
            target=f"#{ticket_channel.name}",
            summary=f"Opened {category.label} ticket #{ticket_channel.name}",
            details={"category": category.key, "subject": subject or None},
        )
        schedule_push_event(
            bot,
            guild.id,
            event_type="new_ticket",
            title=f"🎫 New {category.label} Ticket",
            body=f"{user} opened #{ticket_channel.name}" + (f": {subject[:90]}" if subject else ""),
            url=f"/dashboard/{guild.id}?tab=tickets",
            tag=f"ticket-{guild.id}-{ticket_channel.id}",
        )


def _update_welcome_embed_status(
    embed: discord.Embed, new_status: str
) -> discord.Embed:
    updated = embed.copy()
    for idx, field in enumerate(updated.fields):
        if field.name == "Status":
            updated.set_field_at(idx, name="Status", value=new_status, inline=True)
            return updated
    updated.add_field(name="Status", value=new_status, inline=True)
    return updated


async def _find_welcome_message(channel: Any, bot_user_id: int | None) -> Any | None:
    history_fn = getattr(channel, "history", None)
    if not callable(history_fn):
        return None
    try:
        async for msg in history_fn(limit=15, oldest_first=True):
            author = getattr(msg, "author", None)
            if bot_user_id is not None and getattr(author, "id", None) != bot_user_id:
                continue
            embeds = getattr(msg, "embeds", None) or []
            if embeds and any(f.name == "Opened By" for f in getattr(embeds[0], "fields", [])):
                return msg
    except discord.HTTPException:
        return None
    return None


async def claim_ticket_for_interaction(
    bot: ErlcBot,
    interaction: discord.Interaction,
    guild_id: int,
    already_disabled: bool = False,
) -> None:
    if interaction.guild is None or interaction.guild.id != guild_id:
        await interaction.response.send_message(
            "This ticket button belongs to another server.",
            ephemeral=True,
        )
        return

    config = bot.config_store.get(guild_id)
    parsed_topic = parse_ticket_topic(getattr(interaction.channel, "topic", None))
    category_key = parsed_topic[1] if parsed_topic is not None else None
    if not _is_staff_authorized(interaction.user, config, category_key=category_key, bot=bot):
        await interaction.response.send_message(
            "Only authorized staff can claim tickets.",
            ephemeral=True,
        )
        return

    if already_disabled:
        await interaction.response.send_message(
            "This ticket has already been claimed.",
            ephemeral=True,
        )
        return

    updated_embed: discord.Embed | None = None
    message = interaction.message
    if message is not None and getattr(message, "embeds", None):
        updated_embed = _update_welcome_embed_status(
            message.embeds[0], f"Claimed by {interaction.user.mention}"
        )

    updated_view = TicketControlsView(guild_id=guild_id, claimed=True)
    if updated_embed is not None:
        await interaction.response.edit_message(embed=updated_embed, view=updated_view)
    else:
        await interaction.response.edit_message(view=updated_view)

    try:
        await interaction.followup.send(
            f"{em('partnership', '✋')} Ticket claimed by {interaction.user.mention}."
        )
    except discord.HTTPException:
        pass


def _validate_close_permission(
    bot: ErlcBot,
    interaction: discord.Interaction,
    expected_guild_id: int | None = None,
) -> tuple[bool, str | None, tuple[int, str] | None]:
    if interaction.guild is None:
        return False, "This action can only be used inside a server.", None
    if expected_guild_id is not None and interaction.guild.id != expected_guild_id:
        return False, "This ticket button belongs to another server.", None

    channel = interaction.channel
    parsed = parse_ticket_topic(getattr(channel, "topic", None))
    if channel is None or parsed is None or not hasattr(channel, "delete"):
        return False, "This can only be used inside an open ticket channel.", None

    owner_id, category_key = parsed
    config = bot.config_store.get(interaction.guild.id)
    is_owner = interaction.user.id == owner_id
    is_staff = _is_staff_authorized(interaction.user, config, category_key=category_key, bot=bot)
    if not (is_owner or is_staff):
        return (
            False,
            "Only authorized staff or the ticket owner can close this ticket.",
            None,
        )
    return True, None, parsed


async def finalize_ticket_closure(
    bot: ErlcBot,
    interaction: discord.Interaction,
    *,
    expected_guild_id: int | None = None,
    close_reason: str | None = None,
) -> None:
    """Capture transcript, notify log channel + owner DM, and delete the ticket channel."""
    allowed, err_msg, parsed = _validate_close_permission(
        bot, interaction, expected_guild_id=expected_guild_id
    )
    if not allowed or parsed is None:
        if not interaction.response.is_done():
            await interaction.response.send_message(err_msg or "Cannot close ticket.", ephemeral=True)
        else:
            await interaction.followup.send(err_msg or "Cannot close ticket.", ephemeral=True)
        return

    assert interaction.guild is not None
    channel = interaction.channel
    assert channel is not None
    owner_id, category_key = parsed
    guild = interaction.guild
    config = bot.config_store.get(guild.id)
    cleaned_reason = (close_reason or "").strip() or None

    if not interaction.response.is_done():
        await interaction.response.send_message(
            "🔒 Saving transcript and closing this ticket channel...",
            ephemeral=True,
        )

    category = get_guild_ticket_categories(config).get(category_key)
    category_label = category.label if category else category_key
    category_emoji = category.emoji if category else "🎫"

    owner_user: Any = None
    if hasattr(guild, "get_member"):
        owner_user = guild.get_member(owner_id)
    if owner_user is None and hasattr(bot, "get_user"):
        owner_user = bot.get_user(owner_id)
    if owner_user is None and hasattr(bot, "fetch_user"):
        try:
            owner_user = await bot.fetch_user(owner_id)
        except Exception:
            owner_user = None

    owner_name = (
        str(getattr(owner_user, "display_name", None) or str(owner_user))
        if owner_user is not None
        else f"User {owner_id}"
    )

    transcript_id: str | None = None
    transcript_url: str | None = None
    message_count: int | None = None
    transcript_store = getattr(bot, "transcript_store", None)
    if transcript_store is not None:
        try:
            transcript = await transcript_store.capture_and_save(
                guild=guild,
                channel=channel,
                owner_id=owner_id,
                owner_name=owner_name,
                category_key=category_key,
                category_label=category_label,
                category_emoji=category_emoji,
                closed_by=interaction.user,
                close_reason=cleaned_reason,
            )
            transcript_id = transcript.transcript_id
            transcript_url = build_transcript_url(transcript.transcript_id)
            message_count = transcript.message_count
        except Exception:
            logger.exception(
                "Failed capturing transcript for ticket channel %s in guild %s",
                getattr(channel, "id", None),
                guild.id,
            )

    channel_name = str(getattr(channel, "name", "ticket"))
    await _log_ticket_closure(
        bot=bot,
        guild=guild,
        config=config,
        channel_name=channel_name,
        owner_id=owner_id,
        category_key=category_key,
        closed_by=interaction.user,
        transcript_url=transcript_url,
        message_count=message_count,
        close_reason=cleaned_reason,
    )

    if transcript_url and owner_user is not None:
        await _dm_ticket_transcript(
            owner_user=owner_user,
            guild=guild,
            config=config,
            channel_name=channel_name,
            category_key=category_key,
            closed_by=interaction.user,
            transcript_url=transcript_url,
            message_count=message_count,
            close_reason=cleaned_reason,
        )

    if owner_user is not None and getattr(bot, "db", None) is not None and hasattr(bot.db, "_conn"):
        try:
            from erlc_bot.tickets_extras import send_ticket_rating_prompt

            await send_ticket_rating_prompt(
                bot,
                guild,
                owner_user,
                interaction.user.id,
                transcript_id or f"closed-{getattr(channel, 'id', 0)}",
                channel_name,
            )
        except Exception:
            logger.debug(
                "Could not send ticket rating prompt in guild %s",
                guild.id,
                exc_info=True,
            )

    try:
        delete_reason = f"Ticket closed by {interaction.user} ({interaction.user.id})"
        if cleaned_reason:
            delete_reason = f"{delete_reason}: {cleaned_reason}"[:512]
        await channel.delete(reason=delete_reason)  # type: ignore[union-attr]
    except discord.NotFound:
        return
    except discord.Forbidden:
        try:
            await interaction.followup.send(
                "I couldn't delete this ticket channel. Please check my **Manage Channels** permission.",
                ephemeral=True,
            )
        except discord.HTTPException:
            pass
    except discord.HTTPException as exc:
        logger.warning(
            "Failed to delete ticket channel %s in guild %s: %s",
            getattr(channel, "id", None),
            guild.id,
            exc,
        )


async def close_ticket_for_interaction(
    bot: ErlcBot,
    interaction: discord.Interaction,
    expected_guild_id: int | None = None,
    *,
    close_reason: str | None = None,
    require_confirm: bool = False,
) -> None:
    """Validate permissions and either prompt for confirmation/reason or close immediately."""
    allowed, err_msg, _ = _validate_close_permission(
        bot, interaction, expected_guild_id=expected_guild_id
    )
    if not allowed:
        await interaction.response.send_message(err_msg or "Cannot close ticket.", ephemeral=True)
        return

    if require_confirm:
        modal = TicketCloseModal(
            bot,
            expected_guild_id=expected_guild_id,
            default_reason=close_reason,
        )
        await interaction.response.send_modal(modal)
        return

    await finalize_ticket_closure(
        bot,
        interaction,
        expected_guild_id=expected_guild_id,
        close_reason=close_reason,
    )


async def _log_ticket_closure(
    *,
    bot: ErlcBot,
    guild: discord.Guild,
    config: GuildConfig | None,
    channel_name: str,
    owner_id: int,
    category_key: str,
    closed_by: discord.abc.User,
    transcript_url: str | None = None,
    message_count: int | None = None,
    close_reason: str | None = None,
) -> None:
    log_channel = resolve_log_channel(bot, guild, config)
    if log_channel is None:
        return

    category = get_guild_ticket_categories(config).get(category_key)
    category_display = (
        f"{category.emoji} {category.label}" if category else category_key
    )
    now = datetime.now(timezone.utc)
    ts = int(now.timestamp())
    closer_mention = getattr(closed_by, "mention", f"<@{closed_by.id}>")

    embed = discord.Embed(
        title="🎫 Ticket Closed",
        colour=resolve_embed_colour(config, TICKET_ACCENT_COLOUR),
        timestamp=now,
    )
    embed.add_field(name="Channel", value=f"`#{channel_name}`", inline=True)
    embed.add_field(name="Category", value=category_display, inline=True)
    embed.add_field(name="Ticket Owner", value=f"<@{owner_id}>", inline=True)
    embed.add_field(
        name="Closed By",
        value=f"{closer_mention} (`{closed_by}`)",
        inline=True,
    )
    if close_reason:
        embed.add_field(name="Reason", value=close_reason[:500], inline=False)
    if transcript_url:
        count_note = (
            f" ({message_count} message{'s' if message_count != 1 else ''})"
            if message_count is not None
            else ""
        )
        embed.add_field(
            name="Transcript",
            value=f"[View Transcript]({transcript_url}){count_note}",
            inline=True,
        )
    embed.add_field(name="Timestamp", value=f"<t:{ts}:F> (<t:{ts}:R>)", inline=False)

    from erlc_bot.audit_log import record_audit_event

    await record_audit_event(
        bot,
        guild.id,
        category="tickets",
        action="ticket.close",
        actor_id=closed_by.id,
        actor_name=str(closed_by),
        source="discord",
        target=f"#{channel_name}",
        summary=f"Closed {category_display} ticket #{channel_name}" + (f" ({close_reason[:120]})" if close_reason else ""),
        details={"owner_id": owner_id, "transcript_url": transcript_url, "message_count": message_count},
    )

    try:
        await log_channel.send(
            embed=embed,
            allowed_mentions=discord.AllowedMentions.none(),
        )
    except discord.HTTPException as exc:
        logger.warning(
            "Could not send ticket closure log to channel %s (guild %s): %s",
            getattr(config, "log_channel_id", None),
            guild.id,
            exc,
        )


async def _dm_ticket_transcript(
    *,
    owner_user: Any,
    guild: discord.Guild,
    config: GuildConfig | None,
    channel_name: str,
    category_key: str,
    closed_by: discord.abc.User,
    transcript_url: str,
    message_count: int | None = None,
    close_reason: str | None = None,
) -> None:
    if not hasattr(owner_user, "send"):
        return

    category = get_guild_ticket_categories(config).get(category_key)
    category_display = (
        f"{category.emoji} {category.label}" if category else category_key
    )
    server_name = _resolve_server_name(config, guild)
    now = datetime.now(timezone.utc)
    ts = int(now.timestamp())
    count_note = (
        f" ({message_count} message{'s' if message_count != 1 else ''})"
        if message_count is not None
        else ""
    )

    embed = discord.Embed(
        title="🎫 Ticket Closed — Transcript Ready",
        description=(
            f"Your **{category_display}** ticket (`#{channel_name}`) in **{server_name}** has been closed.\n\n"
            f"📄 **[View Ticket Transcript]({transcript_url})**{count_note}"
        ),
        colour=resolve_embed_colour(config, TICKET_ACCENT_COLOUR),
        timestamp=now,
    )
    embed.add_field(name="Closed By", value=f"`{closed_by}`", inline=True)
    embed.add_field(name="Closed At", value=f"<t:{ts}:F>", inline=True)
    if close_reason:
        embed.add_field(name="Close Reason", value=close_reason[:500], inline=False)
    embed.set_footer(text=f"{server_name} Support")

    try:
        await owner_user.send(embed=embed)
    except (discord.Forbidden, discord.HTTPException):
        logger.debug(
            "Could not DM ticket transcript to user %s (guild %s); DMs may be disabled.",
            getattr(owner_user, "id", None),
            guild.id,
        )


class TicketOpenModal(ui.Modal):
    """Pre-open intake modal collecting Roblox username, subject, and issue details."""

    def __init__(
        self,
        bot: ErlcBot,
        guild_id: int,
        category: TicketCategoryInfo,
        *,
        default_roblox_username: str | None = None,
    ) -> None:
        super().__init__(title=f"Open {category.label}"[:45], timeout=300)
        self.bot = bot
        self.guild_id = guild_id
        self.category = category

        self.roblox_username: ui.TextInput[TicketOpenModal] = ui.TextInput(
            label="Roblox Username (if applicable)",
            placeholder="Your in-game Roblox username",
            default=(default_roblox_username or "")[:64],
            required=False,
            max_length=64,
        )
        self.subject: ui.TextInput[TicketOpenModal] = ui.TextInput(
            label="Subject / Short Summary",
            placeholder="Briefly summarize how we can help",
            required=True,
            max_length=120,
        )
        self.details: ui.TextInput[TicketOpenModal] = ui.TextInput(
            label="Details / Proof (optional)",
            style=discord.TextStyle.paragraph,
            placeholder=(
                "Include order info, usernames, timestamps, or links to proof..."
                if category.key == "executive"
                else "Describe what happened or what you need help with..."
            ),
            required=False,
            max_length=1000,
        )
        self.add_item(self.roblox_username)
        self.add_item(self.subject)
        self.add_item(self.details)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await create_ticket_for_interaction(
            self.bot,
            interaction,
            self.guild_id,
            self.category.key,
            roblox_username=self.roblox_username.value.strip() or None,
            subject=self.subject.value.strip() or None,
            details=self.details.value.strip() or None,
        )


class TicketCloseModal(ui.Modal, title="Confirm Close Ticket"):
    """Confirmation modal with optional closure reason to prevent accidental ticket deletion."""

    def __init__(
        self,
        bot: ErlcBot,
        *,
        expected_guild_id: int | None = None,
        default_reason: str | None = None,
    ) -> None:
        super().__init__(timeout=180)
        self.bot = bot
        self.expected_guild_id = expected_guild_id
        self.reason_input: ui.TextInput[TicketCloseModal] = ui.TextInput(
            label="Close Reason (optional)",
            style=discord.TextStyle.paragraph,
            default=default_reason or "",
            placeholder="e.g. Resolved, Duplicate ticket, No response from user...",
            required=False,
            max_length=400,
        )
        self.add_item(self.reason_input)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await finalize_ticket_closure(
            self.bot,
            interaction,
            expected_guild_id=self.expected_guild_id,
            close_reason=self.reason_input.value.strip() or None,
        )


class TicketCategorySelect(
    ui.DynamicItem[ui.Select],
    template=r"erlc:ticket:select:(?P<guild_id>\d+)",
):
    """Persistent category dropdown for opening support tickets."""

    def __init__(
        self,
        guild_id: int,
        categories: dict[str, TicketCategoryInfo] | None = None,
    ) -> None:
        cats = categories if categories else TICKET_CATEGORIES
        options = [
            discord.SelectOption(
                label=cat.label[:100],
                value=cat.key[:100],
                emoji=_category_select_emoji(cat),
                description=cat.select_description[:100] if cat.select_description else None,
            )
            for cat in list(cats.values())[:25]
        ]
        super().__init__(
            ui.Select(
                custom_id=f"erlc:ticket:select:{guild_id}",
                placeholder="How can we assist you today?",
                min_values=1,
                max_values=1,
                options=options,
            )
        )
        self.guild_id = guild_id

    @classmethod
    async def from_custom_id(  # type: ignore[override]
        cls,
        interaction: discord.Interaction,
        item: ui.Select[Any],
        match: re.Match[str],
    ) -> TicketCategorySelect:
        guild_id = int(match["guild_id"])
        config = None
        client = getattr(interaction, "client", None)
        store = getattr(client, "config_store", None)
        if store is not None and hasattr(store, "get"):
            config = store.get(guild_id)
        return cls(guild_id=guild_id, categories=get_guild_ticket_categories(config))

    async def callback(self, interaction: discord.Interaction) -> None:
        values = list(self.item.values) if self.item.values else []
        if not values and isinstance(interaction.data, dict):
            raw_values = interaction.data.get("values")
            if isinstance(raw_values, list):
                values = [str(v) for v in raw_values]

        if not values:
            await interaction.response.send_message(
                "Please select a support category.",
                ephemeral=True,
            )
            return

        bot: ErlcBot = interaction.client  # type: ignore[assignment]
        license_gate = getattr(bot, "license", None)
        if license_gate is not None and not is_bot_owner(interaction.user, bot):
            decision = license_gate.check_guild_access(self.guild_id, feature="tickets")
            if not decision.allowed:
                await interaction.response.send_message(decision.reason, ephemeral=True)
                return
        category_key = values[0]

        if interaction.guild is None or interaction.guild.id != self.guild_id:
            await interaction.response.send_message(
                "This ticket panel belongs to another server.",
                ephemeral=True,
            )
            return

        config = bot.config_store.get(self.guild_id)
        categories = get_guild_ticket_categories(config)
        category = categories.get(category_key)
        if category is None:
            await interaction.response.send_message(
                "Unknown ticket category selected. Please try again.",
                ephemeral=True,
            )
            return
        per_category = bool(getattr(config, "ticket_per_category_limit", False))
        existing = find_existing_ticket_channel(
            interaction.guild,
            interaction.user.id,
            category_key=category.key if per_category else None,
        )
        if existing is not None:
            scope = f" **{category.label}**" if per_category else ""
            await interaction.response.send_message(
                f"You already have an open{scope} ticket: {existing.mention}. "
                "Please use your existing ticket channel.",
                ephemeral=True,
            )
            return

        db = getattr(bot, "db", None)
        if db is not None and not is_bot_owner(interaction.user, bot):
            bl_entry = await db.run(
                db.get_ticket_blacklist_entry, self.guild_id, interaction.user.id
            )
            if bl_entry is not None:
                reason_note = f" Reason: {bl_entry['reason']}" if bl_entry.get("reason") else ""
                await interaction.response.send_message(
                    f"{em('failure', '❌')} You are currently blacklisted from opening support tickets in this server.{reason_note}",
                    ephemeral=True,
                )
                return

        require_modal = getattr(config, "ticket_require_modal", True) if config is not None else True
        if require_modal:
            await interaction.response.send_modal(
                TicketOpenModal(
                    bot,
                    self.guild_id,
                    category,
                )
            )
            return

        await create_ticket_for_interaction(bot, interaction, self.guild_id, category_key)


class TicketClaimButton(
    ui.DynamicItem[ui.Button],
    template=r"erlc:ticket:claim:(?P<guild_id>\d+)",
):
    """Persistent Claim button on ticket welcome messages (authorized staff only)."""

    def __init__(self, guild_id: int, *, claimed: bool = False) -> None:
        super().__init__(
            ui.Button(
                label="Claimed" if claimed else "Claim Ticket",
                emoji=btn_emoji("partnership", "✋"),
                style=(
                    discord.ButtonStyle.secondary
                    if claimed
                    else discord.ButtonStyle.primary
                ),
                disabled=claimed,
                custom_id=f"erlc:ticket:claim:{guild_id}",
            )
        )
        self.guild_id = guild_id

    @classmethod
    async def from_custom_id(  # type: ignore[override]
        cls,
        interaction: discord.Interaction,
        item: ui.Button[Any],
        match: re.Match[str],
    ) -> TicketClaimButton:
        return cls(guild_id=int(match["guild_id"]), claimed=item.disabled)

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: ErlcBot = interaction.client  # type: ignore[assignment]
        license_gate = getattr(bot, "license", None)
        if license_gate is not None and not is_bot_owner(interaction.user, bot):
            decision = license_gate.check_guild_access(self.guild_id, feature="tickets")
            if not decision.allowed:
                await interaction.response.send_message(decision.reason, ephemeral=True)
                return
        await claim_ticket_for_interaction(
            bot,
            interaction,
            self.guild_id,
            already_disabled=self.item.disabled,
        )


class TicketCloseButton(
    ui.DynamicItem[ui.Button],
    template=r"erlc:ticket:close:(?P<guild_id>\d+)",
):
    """Persistent Close button on ticket welcome messages (opens confirmation & reason modal)."""

    def __init__(self, guild_id: int) -> None:
        super().__init__(
            ui.Button(
                label="Close Ticket",
                emoji="🔒",
                style=discord.ButtonStyle.danger,
                custom_id=f"erlc:ticket:close:{guild_id}",
            )
        )
        self.guild_id = guild_id

    @classmethod
    async def from_custom_id(  # type: ignore[override]
        cls,
        interaction: discord.Interaction,
        item: ui.Button[Any],
        match: re.Match[str],
    ) -> TicketCloseButton:
        return cls(guild_id=int(match["guild_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: ErlcBot = interaction.client  # type: ignore[assignment]
        license_gate = getattr(bot, "license", None)
        if license_gate is not None and not is_bot_owner(interaction.user, bot):
            decision = license_gate.check_guild_access(self.guild_id, feature="tickets")
            if not decision.allowed:
                await interaction.response.send_message(decision.reason, ephemeral=True)
                return
        await close_ticket_for_interaction(
            bot,
            interaction,
            expected_guild_id=self.guild_id,
            require_confirm=True,
        )


TICKET_DYNAMIC_ITEMS = (
    TicketCategorySelect,
    TicketClaimButton,
    TicketCloseButton,
)


class TicketControlsView(ui.View):
    """Persistent Claim + Close button controls posted inside new ticket channels."""

    def __init__(self, guild_id: int, *, claimed: bool = False) -> None:
        super().__init__(timeout=None)
        self.add_item(TicketClaimButton(guild_id=guild_id, claimed=claimed))
        self.add_item(TicketCloseButton(guild_id=guild_id))


class TicketPanelView(ui.LayoutView):
    """Discord Components V2 Ticket Support panel with customizable banner, info card, bottom logo, and dropdown."""

    def __init__(
        self,
        *,
        guild_id: int,
        config: GuildConfig | None = None,
        guild: discord.Guild | None = None,
        server_name: str | None = None,
        icon_url: str | None = None,
        banner_url: str | None = None,
        logo_url: str | None = None,
    ) -> None:
        super().__init__(timeout=None)

        resolved_name = _resolve_server_name(config, guild, override=server_name)
        resolved_icon = _resolve_server_icon(config, guild, override=icon_url)
        resolved_banner = (
            banner_url
            if banner_url is not None
            else getattr(config, "ticket_banner_url", None)
        )
        resolved_logo = (
            logo_url
            if logo_url is not None
            else getattr(config, "ticket_logo_url", None)
        )

        panel_accent = resolve_embed_colour(config, TICKET_ACCENT_COLOUR)

        # 1. Optional top banner card
        if is_valid_http_url(resolved_banner):
            self.add_item(
                ui.Container(
                    ui.MediaGallery(
                        discord.MediaGalleryItem(str(resolved_banner).strip())
                    ),
                    accent_colour=panel_accent,
                )
            )

        # 2. Main support info card (orange accent)
        main_children: list[ui.Item[Any]] = []
        intro_text = (
            f"### {resolved_name}\n"
            "**Need help?**\n"
            "Before opening a ticket, check **FAQ** and **Common Fixes** — many issues can be "
            f"solved without a ticket. Our team is here to ensure your experience with "
            f"**{resolved_name}** is smooth."
        )
        if resolved_icon is not None:
            main_children.append(
                ui.Section(
                    ui.TextDisplay(intro_text),
                    accessory=ui.Thumbnail(resolved_icon),
                )
            )
        else:
            main_children.append(ui.TextDisplay(intro_text))

        categories = get_guild_ticket_categories(config)
        categories_body = "\n\n".join(
            f"{_category_discord_emoji(cat)} **{cat.label}**\n{cat.description}"
            for cat in categories.values()
        )
        main_children.append(ui.TextDisplay(categories_body))

        if is_valid_http_url(resolved_logo):
            main_children.append(
                ui.MediaGallery(
                    discord.MediaGalleryItem(str(resolved_logo).strip())
                )
            )

        self.add_item(
            ui.Container(*main_children, accent_colour=panel_accent)
        )

        # 3. Persistent category select menu underneath
        self.add_item(
            ui.ActionRow(TicketCategorySelect(guild_id=guild_id, categories=categories))
        )


def _resolve_ticket_panel_channel(
    guild: discord.Guild,
    channel_id: int | None,
) -> Any | None:
    if not isinstance(channel_id, int) or isinstance(channel_id, bool):
        return None
    channel = guild.get_channel(channel_id)
    if channel is None:
        get_thread = getattr(guild, "get_thread", None)
        if callable(get_thread):
            channel = get_thread(channel_id)
    if (
        channel is not None
        and hasattr(channel, "send")
        and not isinstance(channel, (discord.CategoryChannel, discord.ForumChannel))
    ):
        return channel
    return None


async def post_or_update_ticket_panel(
    guild: discord.Guild,
    config: GuildConfig,
    channel: discord.abc.Messageable | None = None,
) -> discord.Message | None:
    """Post or edit the auto-updating Ticket Support panel embed."""
    target: Any = channel
    if target is None:
        target = _resolve_ticket_panel_channel(
            guild, getattr(config, "ticket_panel_channel_id", None)
        )
    if (
        target is None
        or not hasattr(target, "send")
        or isinstance(target, (discord.CategoryChannel, discord.ForumChannel))
    ):
        return None

    view = TicketPanelView(
        guild_id=guild.id,
        config=config,
        guild=guild,
    )
    target_channel_id = getattr(target, "id", None)
    existing_channel_id = getattr(config, "ticket_panel_channel_id", None)
    existing_message_id = getattr(config, "ticket_panel_message_id", None)

    if (
        isinstance(existing_message_id, int)
        and not isinstance(existing_message_id, bool)
        and (
            existing_channel_id is None
            or target_channel_id is None
            or existing_channel_id == target_channel_id
        )
    ):
        try:
            if hasattr(target, "get_partial_message"):
                partial = target.get_partial_message(existing_message_id)
                edited = await partial.edit(view=view)
                return edited
            if hasattr(target, "fetch_message"):
                fetched = await target.fetch_message(existing_message_id)
                edited = await fetched.edit(view=view)
                return edited
        except discord.NotFound:
            config.ticket_panel_message_id = None
        except discord.HTTPException as exc:
            logger.warning(
                "Could not edit Ticket Support panel message %s in guild %s: %s",
                existing_message_id,
                guild.id,
                exc,
            )
            return None

    sent = await target.send(view=view)
    if isinstance(target_channel_id, int) and not isinstance(target_channel_id, bool):
        config.ticket_panel_channel_id = target_channel_id
    sent_id = getattr(sent, "id", None)
    if isinstance(sent_id, int) and not isinstance(sent_id, bool):
        config.ticket_panel_message_id = sent_id
    return sent


def build_ticket_group(bot: ErlcBot) -> app_commands.Group:
    """Build the `/ticket` slash command group."""
    group = app_commands.Group(
        name="ticket",
        description="Ticket support commands",
        guild_only=True,
    )

    @group.command(
        name="close",
        description="Close the current support ticket channel",
    )
    @app_commands.describe(reason="Optional reason for closing this ticket")
    async def ticket_close_cmd(
        interaction: discord.Interaction,
        reason: str | None = None,
    ) -> None:
        await close_ticket_for_interaction(
            bot,
            interaction,
            close_reason=reason,
            require_confirm=False,
        )

    @group.command(
        name="add",
        description="Add a member to the current support ticket channel (staff only)",
    )
    @app_commands.describe(member="Member to add to this ticket")
    async def ticket_add_cmd(
        interaction: discord.Interaction,
        member: discord.Member,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Use this inside a server.", ephemeral=True)
            return
        channel = interaction.channel
        parsed = parse_ticket_topic(getattr(channel, "topic", None))
        if channel is None or parsed is None or not hasattr(channel, "set_permissions"):
            await interaction.response.send_message(
                "This can only be used inside an open ticket channel.",
                ephemeral=True,
            )
            return
        config = bot.config_store.get(interaction.guild.id)
        if not _is_staff_authorized(interaction.user, config, category_key=parsed[1], bot=bot):
            await interaction.response.send_message(
                "Only authorized staff can add members to tickets.",
                ephemeral=True,
            )
            return
        try:
            await channel.set_permissions(  # type: ignore[union-attr]
                member,
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                attach_files=True,
                reason=f"Added to ticket by {interaction.user}",
            )
        except discord.HTTPException:
            await interaction.response.send_message(
                "Could not update channel permissions. Check my **Manage Channels** permission.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Added {member.mention} to this ticket."
        )

    @group.command(
        name="remove",
        description="Remove a member from the current support ticket channel (staff only)",
    )
    @app_commands.describe(member="Member to remove from this ticket")
    async def ticket_remove_cmd(
        interaction: discord.Interaction,
        member: discord.Member,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Use this inside a server.", ephemeral=True)
            return
        channel = interaction.channel
        parsed = parse_ticket_topic(getattr(channel, "topic", None))
        if channel is None or parsed is None or not hasattr(channel, "set_permissions"):
            await interaction.response.send_message(
                "This can only be used inside an open ticket channel.",
                ephemeral=True,
            )
            return
        owner_id, category_key = parsed
        config = bot.config_store.get(interaction.guild.id)
        if not _is_staff_authorized(interaction.user, config, category_key=category_key, bot=bot):
            await interaction.response.send_message(
                "Only authorized staff can remove members from tickets.",
                ephemeral=True,
            )
            return
        if member.id == owner_id:
            await interaction.response.send_message(
                "You cannot remove the ticket owner from their own ticket.",
                ephemeral=True,
            )
            return
        try:
            await channel.set_permissions(  # type: ignore[union-attr]
                member,
                overwrite=None,
                reason=f"Removed from ticket by {interaction.user}",
            )
        except discord.HTTPException:
            await interaction.response.send_message(
                "Could not update channel permissions. Check my **Manage Channels** permission.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Removed {member.mention} from this ticket."
        )

    @group.command(
        name="rename",
        description="Rename the current support ticket channel (staff only)",
    )
    @app_commands.describe(name="New ticket channel name")
    async def ticket_rename_cmd(
        interaction: discord.Interaction,
        name: str,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Use this inside a server.", ephemeral=True)
            return
        channel = interaction.channel
        parsed = parse_ticket_topic(getattr(channel, "topic", None))
        if channel is None or parsed is None or not hasattr(channel, "edit"):
            await interaction.response.send_message(
                "This can only be used inside an open ticket channel.",
                ephemeral=True,
            )
            return
        config = bot.config_store.get(interaction.guild.id)
        if not _is_staff_authorized(interaction.user, config, category_key=parsed[1], bot=bot):
            await interaction.response.send_message(
                "Only authorized staff can rename ticket channels.",
                ephemeral=True,
            )
            return
        slug = sanitize_username(name, fallback="ticket")
        new_name = slug if slug.startswith("ticket-") else f"ticket-{slug}"
        new_name = new_name[:100]
        try:
            await channel.edit(name=new_name, reason=f"Ticket renamed by {interaction.user}")  # type: ignore[union-attr]
        except discord.HTTPException:
            await interaction.response.send_message(
                "Could not rename this ticket channel (Discord rate-limits channel renames to 2 per 10 minutes).",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"✏️ Renamed ticket channel to `#{new_name}`."
        )

    @group.command(
        name="unclaim",
        description="Release your claim on this support ticket (staff only)",
    )
    async def ticket_unclaim_cmd(interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Use this inside a server.", ephemeral=True)
            return
        channel = interaction.channel
        parsed = parse_ticket_topic(getattr(channel, "topic", None))
        if channel is None or parsed is None:
            await interaction.response.send_message(
                "This can only be used inside an open ticket channel.",
                ephemeral=True,
            )
            return
        config = bot.config_store.get(interaction.guild.id)
        if not _is_staff_authorized(interaction.user, config, category_key=parsed[1], bot=bot):
            await interaction.response.send_message(
                "Only authorized staff can unclaim tickets.",
                ephemeral=True,
            )
            return

        bot_id = bot.user.id if bot.user is not None else None
        welcome_msg = await _find_welcome_message(channel, bot_id)
        if welcome_msg is not None and getattr(welcome_msg, "embeds", None):
            updated_embed = _update_welcome_embed_status(
                welcome_msg.embeds[0], "Open (Unclaimed)"
            )
            try:
                await welcome_msg.edit(
                    embed=updated_embed,
                    view=TicketControlsView(guild_id=interaction.guild.id, claimed=False),
                )
            except discord.HTTPException:
                pass

        await interaction.response.send_message(
            f"🔓 Ticket unclaimed by {interaction.user.mention}. Another staff member may now claim it."
        )

    @group.command(
        name="transfer",
        description="Transfer this support ticket to another staff member (staff only)",
    )
    @app_commands.describe(staff_member="Staff member to assign this ticket to")
    async def ticket_transfer_cmd(
        interaction: discord.Interaction,
        staff_member: discord.Member,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Use this inside a server.", ephemeral=True)
            return
        channel = interaction.channel
        parsed = parse_ticket_topic(getattr(channel, "topic", None))
        if channel is None or parsed is None:
            await interaction.response.send_message(
                "This can only be used inside an open ticket channel.",
                ephemeral=True,
            )
            return
        config = bot.config_store.get(interaction.guild.id)
        if not _is_staff_authorized(interaction.user, config, category_key=parsed[1], bot=bot):
            await interaction.response.send_message(
                "Only authorized staff can transfer tickets.",
                ephemeral=True,
            )
            return
        if staff_member.bot:
            await interaction.response.send_message(
                "You cannot transfer a ticket to a bot.",
                ephemeral=True,
            )
            return

        if hasattr(channel, "set_permissions"):
            try:
                await channel.set_permissions(  # type: ignore[union-attr]
                    staff_member,
                    view_channel=True,
                    send_messages=True,
                    read_message_history=True,
                    reason=f"Ticket transferred by {interaction.user}",
                )
            except discord.HTTPException:
                pass

        bot_id = bot.user.id if bot.user is not None else None
        welcome_msg = await _find_welcome_message(channel, bot_id)
        if welcome_msg is not None and getattr(welcome_msg, "embeds", None):
            updated_embed = _update_welcome_embed_status(
                welcome_msg.embeds[0], f"Claimed by {staff_member.mention}"
            )
            try:
                await welcome_msg.edit(
                    embed=updated_embed,
                    view=TicketControlsView(guild_id=interaction.guild.id, claimed=True),
                )
            except discord.HTTPException:
                pass

        await interaction.response.send_message(
            f"🔄 Ticket transferred to {staff_member.mention} by {interaction.user.mention}."
        )

    @group.command(
        name="panel",
        description="Post or refresh the Components V2 Ticket Support panel in a channel (Mod Managers only)",
    )
    @app_commands.describe(
        channel="Target text channel for the ticket panel (defaults to current channel)"
    )
    async def ticket_panel_cmd(
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Use this inside a server.", ephemeral=True)
            return
        config = bot.config_store.get(interaction.guild.id)
        if not _can_post_ticket_panel(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                "Only Mod Managers or server administrators can post the ticket support panel.",
                ephemeral=True,
            )
            return
        target = channel or interaction.channel
        if target is None or not hasattr(target, "send") or isinstance(
            target, (discord.CategoryChannel, discord.ForumChannel)
        ):
            await interaction.response.send_message(
                "Please run this in a text channel or specify a valid text channel.",
                ephemeral=True,
            )
            return
        cfg = config if config is not None else GuildConfig()
        target_id = getattr(target, "id", None)
        if isinstance(target_id, int) and cfg.ticket_panel_channel_id != target_id:
            cfg.ticket_panel_channel_id = target_id
            cfg.ticket_panel_message_id = None
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            msg = await post_or_update_ticket_panel(interaction.guild, cfg, target)
        except discord.HTTPException:
            await interaction.edit_original_response(
                content="Could not post the ticket panel. Please check my channel permissions."
            )
            return
        await bot.config_store.set_async(interaction.guild.id, cfg)
        jump = getattr(msg, "jump_url", None)
        link_txt = f" ([View Panel]({jump}))" if jump else ""
        await interaction.edit_original_response(
            content=f"{em('checkmark', '✅')} Ticket Support panel posted in {getattr(target, 'mention', 'the channel')}{link_txt}."
        )

    @group.command(
        name="blacklist",
        description="Prevent a member from opening support tickets (Mod Managers only)",
    )
    @app_commands.describe(
        member="Member to blacklist from tickets",
        reason="Optional reason for blacklisting",
    )
    async def ticket_blacklist_cmd(
        interaction: discord.Interaction,
        member: discord.Member,
        reason: str | None = None,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Use this inside a server.", ephemeral=True)
            return
        config = bot.config_store.get(interaction.guild.id)
        if not is_mod_manager(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                "Only Mod Managers or server administrators can blacklist members from tickets.",
                ephemeral=True,
            )
            return
        if member.bot:
            await interaction.response.send_message("You cannot blacklist a bot.", ephemeral=True)
            return
        await bot.db.run(
            bot.db.add_ticket_blacklist,
            interaction.guild.id,
            member.id,
            interaction.user.id,
            reason=reason,
        )
        reason_part = f" Reason: {reason.strip()}" if reason and reason.strip() else ""
        await interaction.response.send_message(
            f"🚫 Blacklisted {member.mention} from opening support tickets.{reason_part}",
            ephemeral=True,
        )

    @group.command(
        name="unblacklist",
        description="Remove a member from the ticket blacklist (Mod Managers only)",
    )
    @app_commands.describe(member="Member to unblacklist")
    async def ticket_unblacklist_cmd(
        interaction: discord.Interaction,
        member: discord.Member,
    ) -> None:
        if interaction.guild is None:
            await interaction.response.send_message("Use this inside a server.", ephemeral=True)
            return
        config = bot.config_store.get(interaction.guild.id)
        if not is_mod_manager(interaction.user, config, bot=bot):
            await interaction.response.send_message(
                "Only Mod Managers or server administrators can manage the ticket blacklist.",
                ephemeral=True,
            )
            return
        removed = await bot.db.run(
            bot.db.remove_ticket_blacklist, interaction.guild.id, member.id
        )
        if not removed:
            await interaction.response.send_message(
                f"{member.mention} is not currently blacklisted from tickets.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            f"{em('checkmark', '✅')} Removed {member.mention} from the ticket blacklist.",
            ephemeral=True,
        )

    from erlc_bot.tickets_extras import attach_ticket_snippet_subgroup

    attach_ticket_snippet_subgroup(group, bot)
    return group


async def check_stale_tickets_for_guild(
    bot: ErlcBot, guild: discord.Guild, config: GuildConfig
) -> int:
    """Close inactive open tickets when ``config.ticket_auto_close_hours`` is configured.

    Returns the number of stale tickets closed.
    """
    hours = getattr(config, "ticket_auto_close_hours", None)
    if not isinstance(hours, int) or hours < 1:
        return 0
    cutoff_ts = datetime.now(timezone.utc).timestamp() - (hours * 3600.0)
    closed = 0
    bot_user = getattr(bot, "user", None)

    for ch in getattr(guild, "text_channels", None) or []:
        parsed = parse_ticket_topic(getattr(ch, "topic", None))
        if parsed is None:
            continue
        owner_id, category_key = parsed
        last_activity_ts: float | None = None
        try:
            async for last_msg in ch.history(limit=1):
                if isinstance(last_msg.created_at, datetime):
                    last_activity_ts = last_msg.created_at.timestamp()
        except discord.HTTPException:
            continue
        if last_activity_ts is None:
            created = getattr(ch, "created_at", None)
            if isinstance(created, datetime):
                last_activity_ts = created.timestamp()
        if last_activity_ts is None or last_activity_ts > cutoff_ts:
            continue

        category = get_guild_ticket_categories(config).get(category_key)
        category_label = category.label if category else category_key
        category_emoji = category.emoji if category else "🎫"
        owner_member = guild.get_member(owner_id) if hasattr(guild, "get_member") else None
        owner_name = (
            str(owner_member.display_name) if owner_member is not None else f"User {owner_id}"
        )
        close_reason = f"Auto-closed after {hours}h of inactivity"
        transcript_url: str | None = None
        message_count: int | None = None
        if bot_user is not None and getattr(bot, "transcript_store", None) is not None:
            try:
                transcript = await bot.transcript_store.capture_and_save(
                    guild=guild,
                    channel=ch,
                    owner_id=owner_id,
                    owner_name=owner_name,
                    category_key=category_key,
                    category_label=category_label,
                    category_emoji=category_emoji,
                    closed_by=bot_user,
                    close_reason=close_reason,
                )
                transcript_url = build_transcript_url(transcript.transcript_id)
                message_count = transcript.message_count
            except Exception:
                logger.exception("Failed archiving stale ticket %s in guild %s", ch.id, guild.id)
        if bot_user is not None:
            await _log_ticket_closure(
                bot=bot,
                guild=guild,
                config=config,
                channel_name=ch.name,
                owner_id=owner_id,
                category_key=category_key,
                closed_by=bot_user,
                transcript_url=transcript_url,
                message_count=message_count,
                close_reason=close_reason,
            )
        try:
            await ch.delete(reason=close_reason)
            closed += 1
        except discord.HTTPException:
            continue
    return closed


async def escalate_ticket_for_interaction(
    bot: ErlcBot,
    interaction: discord.Interaction,
    ticket_type: str,
    reason: str | None = None,
) -> None:
    """Change the ticket type of the current open ticket channel."""
    if interaction.guild is None:
        await interaction.response.send_message(
            "This command can only be used in a server.",
            ephemeral=True,
        )
        return

    channel = interaction.channel
    parsed = parse_ticket_topic(getattr(channel, "topic", None))
    if channel is None or parsed is None or not hasattr(channel, "edit"):
        await interaction.response.send_message(
            "This command can only be used inside an open support ticket channel.",
            ephemeral=True,
        )
        return

    owner_id, current_key = parsed
    guild = interaction.guild
    config = bot.config_store.get(guild.id)
    if not _is_staff_authorized(interaction.user, config, category_key=current_key, bot=bot):
        await interaction.response.send_message(
            "Only authorized staff can escalate tickets.",
            ephemeral=True,
        )
        return

    categories = get_guild_ticket_categories(config)
    needle = ticket_type.strip().lower()
    target: TicketCategoryInfo | None = categories.get(needle)
    if target is None:
        for cat in categories.values():
            if cat.label.lower() == needle or cat.short_slug.lower() == needle:
                target = cat
                break
    if target is None:
        valid = ", ".join(f"**{c.label}**" for c in categories.values())
        await interaction.response.send_message(
            f"Unknown ticket type `{ticket_type}`. Available types: {valid}.",
            ephemeral=True,
        )
        return

    if target.key == current_key:
        await interaction.response.send_message(
            f"This ticket is already **{target.label}**.",
            ephemeral=True,
        )
        return

    await interaction.response.defer(thinking=True)

    current_cat = categories.get(current_key)
    old_label = current_cat.label if current_cat else current_key.replace("_", " ").title()

    owner_user: discord.abc.User | None = (
        guild.get_member(owner_id) if hasattr(guild, "get_member") else None
    )
    if owner_user is None:
        owner_user = bot.get_user(owner_id)
    if owner_user is None:
        try:
            owner_user = await bot.fetch_user(owner_id)
        except discord.HTTPException:
            owner_user = None
    fallback_owner = owner_user or discord.Object(id=owner_id)

    new_topic = format_ticket_topic(owner_id, target.key)
    new_overwrites = build_ticket_overwrites(
        guild,
        fallback_owner,  # type: ignore[arg-type]
        config,
        category_key=target.key,
    )
    # Preserve any individual members previously added via /ticket add or /ticket transfer
    existing_overwrites = getattr(channel, "overwrites", None) or {}
    for target_obj, ow in existing_overwrites.items():
        if isinstance(target_obj, discord.Member) and target_obj not in new_overwrites:
            new_overwrites[target_obj] = ow

    target_discord_cat = _resolve_ticket_category(guild, config, channel, target.key)
    new_name = (
        build_ticket_channel_name(target.key, owner_user, config=config)
        if owner_user is not None
        else f"ticket-{target.short_slug}-{owner_id}"[:100]
    )

    edit_kwargs: dict[str, Any] = {
        "topic": new_topic,
        "overwrites": new_overwrites,
        "name": new_name,
        "reason": f"Ticket escalated from {old_label} to {target.label} by {interaction.user}",
    }
    if target_discord_cat is not None and target_discord_cat != getattr(channel, "category", None):
        edit_kwargs["category"] = target_discord_cat

    try:
        await channel.edit(**edit_kwargs)  # type: ignore[union-attr]
    except discord.Forbidden:
        await interaction.edit_original_response(
            content=(
                "I don't have permission to update this ticket channel. "
                "Please grant me **Manage Channels** and **Manage Roles**."
            )
        )
        return
    except discord.HTTPException:
        # Retry without renaming in case Discord channel-rename rate limit triggered
        edit_kwargs.pop("name", None)
        try:
            await channel.edit(**edit_kwargs)  # type: ignore[union-attr]
        except discord.HTTPException:
            await interaction.edit_original_response(
                content="Could not update this ticket channel right now. Please try again shortly."
            )
            return

    # Update welcome embed category label if present
    bot_id = bot.user.id if bot.user is not None else None
    welcome_msg = await _find_welcome_message(channel, bot_id)
    if welcome_msg is not None and getattr(welcome_msg, "embeds", None):
        updated_embed = welcome_msg.embeds[0].copy()
        updated_embed.title = f"{target.emoji} {target.label}"
        for idx, field in enumerate(updated_embed.fields):
            if field.name == "Category":
                updated_embed.set_field_at(
                    idx, name="Category", value=target.label, inline=True
                )
                break
        try:
            await welcome_msg.edit(embed=updated_embed)
        except discord.HTTPException:
            pass

    new_role_ids = _get_category_ticket_role_ids(config, target.key)
    ping_str = " ".join(f"<@&{rid}>" for rid in new_role_ids)
    cleaned_reason = (reason or "").strip()[:500]
    desc_lines = [
        f"This ticket has been escalated from **{old_label}** to **{_category_discord_emoji(target)} {target.label}**.",
        f"**Escalated by:** {interaction.user.mention}",
    ]
    if cleaned_reason:
        desc_lines.append(f"**Reason:** {cleaned_reason}")
    if target_discord_cat is not None:
        desc_lines.append(f"**Category:** {target_discord_cat.name}")

    esc_embed = discord.Embed(
        title="Ticket Escalated",
        description="\n".join(desc_lines),
        colour=resolve_embed_colour(config, TICKET_ACCENT_COLOUR),
        timestamp=datetime.now(timezone.utc),
    )
    await interaction.edit_original_response(
        content=ping_str or None,
        embed=esc_embed,
        allowed_mentions=discord.AllowedMentions(
            roles=True, users=True, everyone=False
        ),
    )


def build_escalate_command(bot: ErlcBot) -> app_commands.Command[Any, Any, Any]:
    """Build the top-level ``/escalate`` slash command for changing a ticket's type."""

    @app_commands.command(
        name="escalate",
        description="Change the ticket type of the current support ticket (staff only)",
    )
    @app_commands.describe(
        ticket_type="New ticket type to move/escalate this ticket to",
        reason="Optional reason for escalating this ticket",
    )
    @app_commands.guild_only()
    async def escalate_cmd(
        interaction: discord.Interaction,
        ticket_type: str,
        reason: str | None = None,
    ) -> None:
        await escalate_ticket_for_interaction(
            bot, interaction, ticket_type, reason=reason
        )

    @escalate_cmd.autocomplete("ticket_type")
    async def _ticket_type_autocomplete(
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        guild = interaction.guild
        config = bot.config_store.get(guild.id) if guild is not None else None
        categories = get_guild_ticket_categories(config)
        needle = current.strip().lower()
        choices: list[app_commands.Choice[str]] = []
        for cat in categories.values():
            if needle and needle not in cat.label.lower() and needle not in cat.key.lower():
                continue
            label = f"{cat.emoji} {cat.label}" if cat.emoji else cat.label
            choices.append(app_commands.Choice(name=label[:100], value=cat.key))
            if len(choices) >= 25:
                break
        return choices

    return escalate_cmd
