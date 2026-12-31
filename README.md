# Vector — ER:LC Discord Bot

**Vector** ([vector.joeysamf.dev](https://vector.joeysamf.dev)) is an all-in-one, production-hardened Discord bot and web platform for **Emergency Response: Liberty County (ER:LC)** private servers. Built on `discord.py >= 2.6.0` with **Discord Components V2**, **SQLite persistence**, a **guided browser `/setup` wizard**, **automatic license provisioning**, and an embedded **Discord OAuth2 Web Dashboard**.

---

## Features

### ER:LC Server Management & Live Feeds
- **Components V2 Live Status Panel** — Auto-refreshes every 30 seconds in parallel across servers with header banner, SSU start schedule, server name/owner/join code, player/staff/queue counters, direct **Join In-Game** button, and custom footer notice. Batches status + log feeds in a single ER:LC v2 request when both are enabled.
- **Session Lifecycle Commands (`/ssv`, `/ss`, `/su reminder`, `/su stats`, `/ssd`)** — Supports optional **`co_host`** mentions, persistent vote buttons surviving restarts, automatic transition to **Server Startup** when the vote threshold is met, host leaderboard stats (`/su stats`), custom banners per session state, and instant live status panel refresh.
- **In-Game Command Relay & Helpers (`;`, `/command`, `/players`, `/serverinfo`, `/erlc`)** — Run in-game commands via `;` prefix or `/command` (restricted to configurable command channels), inspect live players (`/players [team]`), vehicles (`/erlc vehicles`), and bans (`/erlc bans`), or use quick moderation commands with live online-player autocomplete (`/erlc kick`, `/erlc ban`, `/erlc unban`, `/erlc pm`, `/erlc hint`, `/erlc announce`, `/erlc modcalls`).
- **Live ER:LC Log Feeds, 30-Day History, Risk Alerts & Interactive Mod Calls** — Background polling of ER:LC v2 **Join/Leave Logs**, **Kill Logs**, **In-Game Command Logs**, and **Mod Calls** with SQLite cursor deduplication, 30-day searchable player log history (`/erlc history`), high-risk in-game command alerts (`:ban`, `:kick`, `:shutdown`, `:kill`, `:m`, `:h`), and **interactive Mod Call cards** with persistent **Claim / Unclaim / Resolve** buttons and staff response-time tracking.
- **Player Moderation Cases (`/case`, `/modlog`) & Web Ban Appeals (`/appeal/{guild_id}`)** — Numbered player punishment cases (Warn, Kick, Ban, Note) with evidence attachments, optional join-alert flagging when a flagged player joins the ER:LC server, and a public Ban Appeals web portal with Discord & dashboard review cards featuring one-click in-game `:unban` execution.
- **Scheduled SSUs, Telemetry & In-Game Automation (`/ssu`)** — Schedule one-off or weekly recurring SSUs with 30m/5m reminders, Discord Scheduled Events, and optional auto-SSV; track 24h/7d live player/staff/queue telemetry; and automate rotating in-game hints and low staff-to-player ratio alerts.
- **Live Stats Voice Channels** — Auto-updating Member Count and live ER:LC Join Code channels.

### Support Tickets, Transcripts & Web Dashboard
- **Components V2 Ticket System (`/ticket panel`, `/ticket close`, `/ticket add`, `/ticket remove`, `/ticket rename`, `/ticket unclaim`, `/ticket transfer`, `/ticket blacklist`, `/ticket unblacklist`, `/ticket snippet`, `/escalate`)** — Custom multi-category ticket types (**General**, **Internal Affairs**, **Executive**, or your own custom categories), per-category role visibility & pings, canned response snippets (`/ticket snippet`), post-close 1★–5★ ticket satisfaction rating DMs, ticket blacklist enforcement, optional **pre-open intake modal**, configurable **1-per-category vs. 1-total** open ticket limit, **stale ticket auto-close**, and a **close confirmation & reason modal**.
- **Rich Ticket Transcripts, SLA Metrics & FTS5 Search** — Automatically captures closed ticket history with reply references, full Discord markdown rendering (code blocks, inline code, quotes, mentions, timestamps), local attachment archiving, first-response, resolution SLA & satisfaction metrics, and fast SQLite FTS5 full-text search in the web dashboard (`/transcript/{id}`).
- **Scene-by-Scene Landing Page & Discord OAuth2 Web Dashboard (`vector.joeysamf.dev`)** — Built-in `aiohttp` web server (`:8787`) featuring:
  - **6-Scene Scroll-Driven Landing Page** with parallax depth, morphing ambient backdrops, interactive Setup Wizard preview, floating scene rail, and **hourly-cached live server & member counts** (`/api/stats`).
  - **Mobile-First Responsive Design** across all pages with a frosted-glass **dropdown top menu** on phones.
  - **Server Overview, Staff Ops, Live ER:LC Console (`/dashboard/{id}/erlc`), Applications Portal (`/dashboard/{id}/applications`, `/apply/{id}`), & Visual Embed Builder (`/dashboard/{id}/builder`)** — Live telemetry charts, audited web moderation actions, custom staff application forms, Components V2 / embed announcement studio with presets, clickable Join Code, open tickets, transcripts, active shifts, infraction counts, and ticket SLA + rating summaries.
  - **Guided Browser Setup Wizard (`/setup/{guild_id}`)** — Visual step-by-step setup with live Discord embed previews, encrypted ER:LC API key testing, direct banner & bot avatar uploads (`/upload`), and role hierarchy checks.
  - **Opt-In Public Server Library (`/servers`) & Shareable Server Pages (`/s/{slug}`)** — Searchable public library of opted-in ER:LC servers with live player counts, SSU status badges, join buttons, Discord invites, SSU schedules, open applications, and ban appeal links.
  - **PWA Web Push Notifications & Interactive Audit Log (`/dashboard/{id}/audit`)** — Native RFC 8291/8292 browser & mobile PWA push alerts (high-risk commands, mod calls, new tickets, low-staff alerts, flagged joins, ban appeals) and a filterable/CSV-exportable audit log of all Discord & dashboard actions.
  - **SQLite-persisted sessions** with periodic expiry pruning, CSRF protection, `/health` & owner-only `/health/details` diagnostics, and strict security headers (`CSP`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `X-Content-Type-Options: nosniff`).

### Staff Operations & Community Utilities
- **Interactive Staff Shifts & Weekly Quota Digest (`/shift manage`, `/shift active`, `/shift leaderboard`, `/shift quota`, `/shift digest`)** — Single Melonly-style `/shift manage` control panel with live On-Duty / On-Break / Offline status, persistent **Start Shift**, **Take Break**, **Resume Shift**, **End Shift**, and **Refresh** buttons, total shift & break times, weekly Activity Quota `% ✅`, LOA-aware automated weekly quota digests, recent shifts history, and optional shift log channel announcements.
- **Staff Applications (`/apply`, `/applications`) & Unified Staff Profiles (`/staff profile`)** — Custom application forms (Discord modal for ≤5 questions, web portal `/apply/{guild_id}/{form_id}` for longer forms) with persistent **Accept / Interview / Deny** review cards and automatic role assignment, plus a consolidated `/staff profile` summary of shifts, LOAs, feedback, and active infractions.
- **Staff LOA Requests (`/loa request`, `/loa list`, `/loa cancel`)** — Leave-of-absence workflow with persistent **Approve / Deny** buttons for admins, automatic `[LOA]` nickname prefixing, and DM notifications.
- **Staff Management (`/promote`, `/demote`, `/infraction`)** — Automated role sync, structured promotion/demotion/infraction cards, optional infraction expiry (`expires_in_days`), automatic strike escalation alerts, and audit logging.
- **Sticky Staff Feedback (`/staff feedback`) & Community Suggestions (`/suggest`, `/suggestion`)** — 1–5 star staff reviews with a persistent **Report as Spam** moderation button and burst-debounced sticky panel, plus community suggestions with persistent Upvote/Downvote toggles, auto-threads, status management, and leaderboards.
- **Auto-Roles, Reaction Roles & Welcome Messages (`/autorole`)** — Automatic join roles, interactive reaction-role panels, and customizable welcome messages.
- **Join-to-Create Mod Scenes** — Automatically creates temporary `Mod Scene N` voice channels when staff join the configured lobby VC and deletes them when empty (including startup cleanup).
- **Voice Channel Music Player (`/play`, `/playlist`, `/savedplaylist`, `/replay`, `/247`, `/skip`, `/shuffle`, `/pause`, `/resume`, `/volume`, `/queue`, `/remove`, `/clear`, `/nowplaying`, `/loop`, `/stop`)** — Supports **Apple Music**, **Spotify**, **YouTube** (with optional `YTDLP_COOKIES_FILE`), and text search with background track prefetching, saved server playlists, **24/7 mode**, track replay, **Loop modes** (`off` / `track` / `queue`), **paginated `/queue`**, optional **DJ roles**, and live voice controls.
- **Admin Utilities (`/setup`, `/upload`, `/purge`, `/activate`, `/license`)** — 3-tier permission model (Mods, Admins, Mod Managers), direct device image uploads with SSRF protection, and bulk message purging.

### Automatic Licensing & Owner Control Plane (`/admin`)
- **Automatic License Key Generation on `/setup`** — New servers can run `/setup` (or click the direct setup link sent in the server-join welcome DM). Finishing web setup automatically generates a dedicated hosted license key and activates the bot immediately—no manual key requests required.
- **Clean Auto-Key Cleanup on Bot Removal** — If a server removes Vector, its active auto-generated key is automatically cleaned up without blacklisting the server, so re-inviting later works seamlessly.
- **Owner Control Plane (`/admin`)** — Owner-only web panel for issuing/suspending/revoking/deleting keys, tracking command usage & online instances, inspecting/editing encrypted `GuildConfig` snapshots, toggling per-key/per-server feature access, and queuing/sending server-owner update notices (`/admin/updates`).

### Production Hardening
- **SQLite (`data/bot.db`)** persistence for guild configs (auto-migrating legacy `guilds.json`), dashboard sessions, FTS5 transcript search index, shifts, LOAs, saved playlists, licensing, and ER:LC log cursors.
- **Automated Online SQLite Backups & Docker `PUID`/`PGID` Entrypoint** — Crash-safe daily `.backup()` gzip snapshots (`data/backups/`) with retention rotation, optional `BACKUP_WEBHOOK_URL` uploads, owner `/admin/backups` management, and automatic container UID/GID alignment on bind mounts.
- **Soft-Delete Recovery** — Accidentally kicking the bot preserves server configuration for 7 days and automatically restores it if re-invited.
- **Smart Command Sync & Panel Fingerprinting** — Hashes the command tree to skip redundant global syncs, and skips unchanged periodic panel edits.
- **Global Error Handler, Webhook Alerts, Rate-Limit Backoff & Fernet Encryption** — Clean ephemeral error responses with optional `ERROR_WEBHOOK_URL` alerts, shared `aiohttp` sessions with `429 Retry-After` handling, and Fernet encryption at rest (`CONFIG_ENCRYPTION_KEY`).

---

## Installation & Setup

### Option 1: Local Python / Poetry
1. **Install dependencies:**
   ```bash
   poetry install
   # or with pip:
   python -m pip install -e .
   ```

2. **Configure environment variables:**
   ```bash
   cp .env.example .env
   ```
   Fill in `DISCORD_TOKEN`, `CONFIG_ENCRYPTION_KEY`, and (for the web dashboard) `DISCORD_CLIENT_SECRET`, `DASHBOARD_BASE_URL` (e.g. `https://vector.joeysamf.dev`), and `DASHBOARD_SESSION_SECRET`.

3. **Enable Discord Bot Intents:**
   In the [Discord Developer Portal](https://discord.com/developers/applications), enable **Message Content Intent** and **Server Members Intent** under **Bot → Privileged Gateway Intents**. For the web dashboard, add `<DASHBOARD_BASE_URL>/auth/callback` under **OAuth2 → Redirects**.

4. **Start the bot:**
   ```bash
   poetry run erlc-bot
   # or:
   python bot.py
   ```

### Option 2: Docker Compose (Prebuilt GHCR Image + Auto-Updates)
Vector automatically builds and publishes `ghcr.io/joeysamf/vector:latest` on every push to `master` once CI passes. The included `docker-compose.yml` pulls that image and runs Watchtower to auto-update the container every 5 minutes:

```bash
cp .env.example .env
touch guilds.json
mkdir -p data
docker compose pull
docker compose up -d
```
The dashboard exposes a healthcheck endpoint at `http://localhost:8787/health`.

To build from local source instead:
```bash
docker build -t ghcr.io/joeysamf/vector:latest .
docker compose up -d vector
```

---

## Development & Testing

```bash
poetry run ruff check erlc_bot tests
poetry run mypy erlc_bot
poetry run pytest -v
```

---

## Security Best Practices

- **Never commit `.env`, `guilds.json`, or `data/` to Git.** All are excluded in `.gitignore`.
- Set `CONFIG_ENCRYPTION_KEY` in `.env` so ER:LC API keys are encrypted at rest with Fernet (`enc:v1:...`).
- Set a strong random `DASHBOARD_SESSION_SECRET` and serve the dashboard behind HTTPS (e.g., Caddy / Nginx / Cloudflare Tunnel) so session cookies use the `Secure` flag.

---

## Links & License

- **Website & Dashboard:** [vector.joeysamf.dev](https://vector.joeysamf.dev)
- **GitHub Repository:** [github.com/Joeysamf/Vector](https://github.com/Joeysamf/Vector)
- **ER:LC API Docs:** [apidocs.policeroleplay.community](https://apidocs.policeroleplay.community/)
- Licensed under the **MIT License** (`LICENSE.md`).
