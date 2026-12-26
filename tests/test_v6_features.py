"""Comprehensive tests for Vector v6 features:
- Player Moderation Cases (/case, /modlog) & Flagged Join Alerts
- Interactive Mod Call Claims & Response-Time Tracking
- Web Ban Appeals Portal (/appeal/{guild_id}) with one-click :unban
- Opt-In Public Server Library (/servers) & Server Pages (/s/{slug})
- Interactive Audit Log Viewer & CSV/JSON Export
- PWA Web Push Notifications (RFC 8291 aes128gcm round-trip + RFC 8292 VAPID)
- Automated Online SQLite Backups & Docker PUID/PGID Entrypoint
"""

from __future__ import annotations

import base64
import gzip
import json
import secrets
import sqlite3
import struct
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from erlc_bot.audit_log import get_audit_log_store, record_audit_event
from erlc_bot.backups import (
    create_sqlite_backup,
    delete_sqlite_backup,
    list_sqlite_backups,
    run_scheduled_backup_tick,
)
from erlc_bot.ban_appeals import (
    get_ban_appeals_store,
    process_ban_appeal_decision,
)
from erlc_bot.config import ConfigStore, GuildConfig
from erlc_bot.dashboard import DashboardSession, SESSION_COOKIE_NAME, TicketDashboardServer
from erlc_bot.database import BotDatabase
from erlc_bot.moderation import (
    get_moderation_store,
    maybe_alert_flagged_player_join,
    parse_erlc_player,
)
from erlc_bot.server_directory import collect_public_servers, normalize_server_slug
from erlc_bot.web_push import (
    build_vapid_headers,
    encrypt_web_push_payload,
    generate_vapid_keypair,
    get_web_push_store,
)


def _make_fake_bot(tmp_path: Path, *, guild_id: int = 123456789) -> tuple[SimpleNamespace, BotDatabase, SimpleNamespace]:
    db = BotDatabase(tmp_path / "bot.db")
    cfg_store = ConfigStore(tmp_path / "guilds.json", db=db)

    text_ch = SimpleNamespace(
        id=999001,
        name="staff-logs",
        position=0,
        send=AsyncMock(return_value=SimpleNamespace(id=777001)),
        get_partial_message=lambda mid: SimpleNamespace(edit=AsyncMock()),
    )

    guild = SimpleNamespace(
        id=guild_id,
        name="Liberty County RP",
        member_count=420,
        icon=None,
        text_channels=[text_ch],
        roles=[],
        get_channel=lambda cid: text_ch if cid == text_ch.id else None,
        get_member=lambda uid: SimpleNamespace(
            id=uid,
            name="AdminUser",
            display_name="AdminUser",
            roles=[],
            guild_permissions=SimpleNamespace(administrator=True, manage_guild=True),
        ),
        get_role=lambda rid: None,
    )

    erlc = SimpleNamespace(
        run_command=AsyncMock(return_value=(True, "")),
        fetch_server_status=AsyncMock(return_value=None),
        rate_limit_status=lambda: {},
    )

    bot = SimpleNamespace(
        db=db,
        config_store=cfg_store,
        erlc=erlc,
        guilds=[guild],
        user=SimpleNamespace(id=555555, name="Vector"),
        latency=0.04,
        license=None,
        transcripts=None,
        music=None,
        get_guild=lambda gid: guild if int(gid) == guild_id else None,
        get_channel=lambda cid: text_ch if cid == text_ch.id else None,
        get_user=lambda uid: SimpleNamespace(id=uid, send=AsyncMock()),
        fetch_user=AsyncMock(return_value=SimpleNamespace(id=888, send=AsyncMock())),
        refresh_guild_embeds=AsyncMock(),
    )
    return bot, db, guild


def _add_staff_session(server: TicketDashboardServer, *, guild_id: int = 123456789, user_id: int = 42) -> tuple[str, DashboardSession]:
    sid = "test-session-v6"
    session = DashboardSession(
        session_id=sid,
        user_id=user_id,
        username="admin",
        global_name="AdminUser",
        avatar_url=None,
        guilds=[{"id": str(guild_id), "name": "Liberty County RP", "owner": True, "permissions": "8"}],
        expires_at=time.time() + 3600,
        csrf_token="csrf-v6-token",
    )
    server._sessions[sid] = session
    cookie_val = server._sign_token(sid)
    return cookie_val, session


# ---------------------------------------------------------------------------
# 1. GuildConfig v6 round-trip
# ---------------------------------------------------------------------------


def test_guild_config_v6_roundtrip() -> None:
    cfg = GuildConfig(
        mod_case_alert_channel_id=111,
        ban_appeals_enabled=True,
        ban_appeal_channel_id=222,
        ban_appeal_ping_role_ids=[333, 444],
        ban_appeal_intro="Be honest.",
        ban_appeal_questions=["Why banned?", "Why unban?"],
        ban_appeal_auto_unban=False,
        public_directory_enabled=True,
        public_slug="liberty-county",
        public_tagline="Strict RP daily SSUs",
        public_description="Welcome to Liberty County RP.",
        public_invite_url="https://discord.gg/example",
        public_tags=["Strict RP", "Daily SSUs"],
        public_show_join_code=False,
        public_show_applications=False,
        public_show_appeals=False,
    )
    restored = GuildConfig.from_dict(cfg.to_dict())
    assert restored.mod_case_alert_channel_id == 111
    assert restored.ban_appeals_enabled is True
    assert restored.ban_appeal_channel_id == 222
    assert restored.ban_appeal_ping_role_ids == [333, 444]
    assert restored.ban_appeal_intro == "Be honest."
    assert restored.ban_appeal_questions == ["Why banned?", "Why unban?"]
    assert restored.ban_appeal_auto_unban is False
    assert restored.public_directory_enabled is True
    assert restored.public_slug == "liberty-county"
    assert restored.public_tagline == "Strict RP daily SSUs"
    assert restored.public_description == "Welcome to Liberty County RP."
    assert restored.public_invite_url == "https://discord.gg/example"
    assert restored.public_tags == ["Strict RP", "Daily SSUs"]
    assert restored.public_show_join_code is False
    assert restored.public_show_applications is False
    assert restored.public_show_appeals is False


# ---------------------------------------------------------------------------
# 2. Player Moderation Cases, Flagged Join Alerts & Mod Call Claims
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_moderation_cases_flagged_join_and_mod_calls(tmp_path: Path) -> None:
    bot, db, guild = _make_fake_bot(tmp_path)
    store = get_moderation_store(db)

    assert parse_erlc_player("OfficerJoe:987654") == ("OfficerJoe", "987654")

    c1 = store.create_case(
        guild_id=guild.id,
        target_username="Troublemaker99",
        target_roblox_id="555111",
        action_type="warn",
        reason="RDM at gas station",
        moderator_id=42,
        moderator_name="ModOne",
        evidence_url="https://example.com/clip.mp4",
        flagged=True,
    )
    c2 = store.create_case(
        guild_id=guild.id,
        target_username="Troublemaker99",
        action_type="ban",
        reason="Repeated VDM",
        moderator_id=42,
        moderator_name="ModOne",
        flagged=False,
    )
    assert c1["case_number"] == 1
    assert c2["case_number"] == 2

    cases, total = store.list_cases(guild.id, player_query="troublemaker99")
    assert total == 2
    assert [c["case_number"] for c in cases] == [2, 1]

    # Flagged join alert triggers for Join=True
    cfg = GuildConfig(mod_case_alert_channel_id=guild.text_channels[0].id)
    count = await maybe_alert_flagged_player_join(
        bot,
        guild.id,
        cfg,
        {"Join": True, "Player": "troublemaker99:555111"},
        guild.text_channels[0],
    )
    assert count == 1
    assert guild.text_channels[0].send.await_count == 1

    # Leaving does not trigger flagged alert
    count_leave = await maybe_alert_flagged_player_join(
        bot,
        guild.id,
        cfg,
        {"Join": False, "Player": "troublemaker99:555111"},
        guild.text_channels[0],
    )
    assert count_leave == 0

    # Voiding clears flag
    voided = store.void_case(guild.id, 1, voided_by="Admin", void_reason="Wrong user")
    assert voided is not None and voided["voided_at"] is not None and voided["flagged"] is False
    assert store.get_flagged_cases_for_player(guild.id, "Troublemaker99") == []

    # Interactive Mod Call Claims & response-time tracking
    called_at = time.time() - 45.0
    mc = store.record_mod_call(
        guild_id=guild.id,
        entry_key="mc-1",
        caller_raw="CitizenA:112233",
        called_at=called_at,
    )
    assert mc["status"] == "open"
    claimed = store.claim_mod_call(guild.id, mc["id"], user_id=77, user_name="Staff77", now=called_at + 30.0)
    assert claimed is not None and claimed["status"] == "claimed"
    assert claimed["response_seconds"] == pytest.approx(30.0)

    resolved = store.resolve_mod_call(
        guild.id, mc["id"], user_id=77, user_name="Staff77", note="Warned player", now=called_at + 90.0
    )
    assert resolved is not None and resolved["status"] == "resolved"

    staff_stats = store.get_staff_modcall_stats(guild.id, 77)
    assert staff_stats["claimed"] == 1
    assert staff_stats["resolved"] == 1
    assert staff_stats["avg_response_seconds"] == pytest.approx(30.0)
    db.close()


# ---------------------------------------------------------------------------
# 3. Web Ban Appeals Portal & One-Click :unban
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ban_appeals_portal_and_one_click_unban(tmp_path: Path) -> None:
    bot, db, guild = _make_fake_bot(tmp_path)
    cfg = GuildConfig(
        server_key="srv-key",
        authorization="auth-key",
        ban_appeals_enabled=True,
        ban_appeal_channel_id=guild.text_channels[0].id,
        ban_appeal_questions=["Why were you banned?", "Why should we unban you?"],
    )
    bot.config_store.set(guild.id, cfg)

    server = TicketDashboardServer(bot, base_url="https://vector.joeysamf.dev")
    async with TestClient(TestServer(server.app)) as client:
        # GET public appeal form
        resp = await client.get(f"/appeal/{guild.id}")
        assert resp.status == 200
        text = await resp.text()
        assert "Ban Appeal" in text

        # POST appeal submission
        post_resp = await client.post(
            f"/appeal/{guild.id}",
            data={
                "roblox_username": "ReformedPlayer",
                "discord_username": "reformed#0",
                "q_0": "I broke NLR once.",
                "q_1": "I read all rules and won't do it again.",
            },
            allow_redirects=False,
        )
        assert post_resp.status == 302
        assert "submitted=1" in post_resp.headers["Location"]

    store = get_ban_appeals_store(db)
    appeals = store.list_appeals(guild.id)
    assert len(appeals) == 1
    assert appeals[0]["roblox_username"] == "ReformedPlayer"

    # Approve with one-click :unban
    result = await process_ban_appeal_decision(
        bot,
        guild,
        appeals[0]["id"],
        approve=True,
        run_unban=True,
        reviewer_id=42,
        reviewer_name="AdminUser",
        review_note="Welcome back!",
        source="web",
    )
    assert result["ok"] is True
    assert result["appeal"]["status"] == "approved"
    assert result["appeal"]["unban_executed"] is True
    bot.erlc.run_command.assert_awaited_once_with("auth-key", "srv-key", ":unban ReformedPlayer")

    # Audit log captured both submit and approve
    audit_entries, total = get_audit_log_store(db).query_entries(guild.id, category="appeals")
    assert total == 2
    assert {e["action"] for e in audit_entries} == {"appeal.submit", "appeal.approve"}
    db.close()


# ---------------------------------------------------------------------------
# 4. Opt-In Public Server Library & Server Pages
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_public_server_library_and_individual_page(tmp_path: Path) -> None:
    bot, db, guild = _make_fake_bot(tmp_path)
    assert normalize_server_slug("Liberty County RP!!!") == "liberty-county-rp"

    # Initially NOT opted in -> empty library and 404 server page
    bot.config_store.set(guild.id, GuildConfig(public_directory_enabled=False))
    server = TicketDashboardServer(bot, base_url="https://vector.joeysamf.dev")
    async with TestClient(TestServer(server.app)) as client:
        api_empty = await client.get("/api/servers")
        assert (await api_empty.json())["count"] == 0

        # Opt in via dashboard
        cookie_val, sess = _add_staff_session(server, guild_id=guild.id)
        save_resp = await client.post(
            f"/dashboard/{guild.id}/public-page",
            cookies={SESSION_COOKIE_NAME: cookie_val},
            data={
                "csrf_token": sess.csrf_token,
                "public_directory_enabled": "1",
                "public_slug": "liberty-rp",
                "public_invite_url": "https://discord.gg/liberty",
                "public_tagline": "Serious daily ER:LC roleplay",
                "public_description": "Full server rules and active departments.",
                "public_tags": "Strict RP, Daily SSUs",
                "public_show_join_code": "1",
                "public_show_applications": "1",
                "public_show_appeals": "1",
            },
            allow_redirects=False,
        )
        assert save_resp.status == 302

        # Now visible in /servers, /api/servers, and /s/liberty-rp
        lib_resp = await client.get("/servers")
        assert lib_resp.status == 200
        lib_html = await lib_resp.text()
        assert "Liberty County RP" in lib_html
        assert "/s/liberty-rp" in lib_html
        assert "Standby" not in lib_html

        api_resp = await client.get("/api/servers")
        api_data = await api_resp.json()
        assert api_data["count"] == 1
        assert api_data["servers"][0]["slug"] == "liberty-rp"
        assert api_data["servers"][0]["max_players"] == 60

        page_resp = await client.get("/s/liberty-rp")
        assert page_resp.status == 200
        page_html = await page_resp.text()
        assert "Full server rules and active departments." in page_html
        assert "https://discord.gg/liberty" in page_html
        assert "0 / 60" in page_html
        assert "Standby" not in page_html

        # 1-click quick-list works directly from /servers
        bot.config_store.set(guild.id, GuildConfig(public_directory_enabled=False))
        ql_resp = await client.post(
            "/servers/quick-list",
            cookies={SESSION_COOKIE_NAME: cookie_val},
            data={
                "csrf_token": sess.csrf_token,
                "guild_id": str(guild.id),
                "public_invite_url": "https://discord.gg/quick",
                "public_tagline": "Quick listed!",
            },
            allow_redirects=False,
        )
        assert ql_resp.status == 302
        assert ql_resp.headers["Location"] == "/s/liberty-county-rp"
        assert len(collect_public_servers(bot)) == 1
    db.close()


# ---------------------------------------------------------------------------
# 5. Interactive Audit Log Viewer & Export
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_audit_log_viewer_and_csv_export(tmp_path: Path) -> None:
    bot, db, guild = _make_fake_bot(tmp_path)
    bot.config_store.set(guild.id, GuildConfig())
    await record_audit_event(
        bot,
        guild.id,
        category="erlc",
        action="erlc.command",
        actor_id=42,
        actor_name="AdminUser",
        source="discord",
        target="PlayerOne",
        summary="Executed :kick PlayerOne FRP",
    )
    await record_audit_event(
        bot,
        guild.id,
        category="settings",
        action="settings.update",
        actor_id=42,
        actor_name="AdminUser",
        source="web",
        summary="Updated settings",
    )

    server = TicketDashboardServer(bot, base_url="https://vector.joeysamf.dev")
    cookie_val, _ = _add_staff_session(server, guild_id=guild.id)
    async with TestClient(TestServer(server.app)) as client:
        page = await client.get(
            f"/dashboard/{guild.id}/audit?category=erlc",
            cookies={SESSION_COOKIE_NAME: cookie_val},
        )
        assert page.status == 200
        body = await page.text()
        assert "Executed :kick PlayerOne FRP" in body
        assert "Updated settings" not in body

        csv_resp = await client.get(
            f"/api/dashboard/{guild.id}/audit?format=csv",
            cookies={SESSION_COOKIE_NAME: cookie_val},
        )
        assert csv_resp.status == 200
        csv_text = await csv_resp.text()
        assert "erlc.command" in csv_text
        assert "settings.update" in csv_text
    db.close()


# ---------------------------------------------------------------------------
# 6. PWA Web Push (RFC 8291 aes128gcm round-trip + RFC 8292 VAPID + Routes)
# ---------------------------------------------------------------------------


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def test_web_push_rfc8291_aes128gcm_roundtrip_and_vapid() -> None:
    # Receiver generates P-256 subscription keys
    ua_priv = ec.generate_private_key(ec.SECP256R1())
    ua_pub_bytes = ua_priv.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    auth_secret = secrets.token_bytes(16)

    plaintext = json.dumps({"title": "Mod Call", "body": "Player needs help!"}).encode("utf-8")
    encrypted = encrypt_web_push_payload(
        plaintext,
        p256dh_b64=_b64url(ua_pub_bytes),
        auth_b64=_b64url(auth_secret),
    )

    # Parse RFC 8188/8291 header and decrypt as receiver
    salt = encrypted[:16]
    _rs = struct.unpack("!I", encrypted[16:20])[0]
    keyid_len = encrypted[20]
    assert keyid_len == 65
    as_pub_bytes = encrypted[21 : 21 + keyid_len]
    ciphertext = encrypted[21 + keyid_len :]

    as_pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_pub_bytes)
    shared = ua_priv.exchange(ec.ECDH(), as_pub)
    ikm = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=auth_secret,
        info=b"WebPush: info\x00" + ua_pub_bytes + as_pub_bytes,
    ).derive(shared)
    cek = HKDF(
        algorithm=hashes.SHA256(),
        length=16,
        salt=salt,
        info=b"Content-Encoding: aes128gcm\x00",
    ).derive(ikm)
    nonce = HKDF(
        algorithm=hashes.SHA256(),
        length=12,
        salt=salt,
        info=b"Content-Encoding: nonce\x00",
    ).derive(ikm)
    decrypted = AESGCM(cek).decrypt(nonce, ciphertext, None)
    assert decrypted.endswith(b"\x02")
    assert decrypted[:-1] == plaintext

    # RFC 8292 VAPID JWT header structure
    priv_pem, pub_b64 = generate_vapid_keypair()
    headers = build_vapid_headers(
        "https://fcm.googleapis.com/fcm/send/test-token",
        private_key_raw=priv_pem,
        public_key_b64=pub_b64,
    )
    assert headers["Authorization"].startswith("vapid t=")
    assert f", k={pub_b64}" in headers["Authorization"]


@pytest.mark.asyncio
async def test_web_push_routes_and_service_worker(tmp_path: Path) -> None:
    bot, db, guild = _make_fake_bot(tmp_path)
    bot.config_store.set(guild.id, GuildConfig())
    server = TicketDashboardServer(bot, base_url="https://vector.joeysamf.dev")
    cookie_val, sess = _add_staff_session(server, guild_id=guild.id)

    ua_priv = ec.generate_private_key(ec.SECP256R1())
    ua_pub = _b64url(
        ua_priv.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
    )
    auth = _b64url(secrets.token_bytes(16))

    async with TestClient(TestServer(server.app)) as client:
        sw_resp = await client.get("/sw.js")
        sw_js = await sw_resp.text()
        assert "addEventListener('push'" in sw_js
        assert "addEventListener('notificationclick'" in sw_js

        key_resp = await client.get("/api/push/vapid-public-key")
        key_data = await key_resp.json()
        assert len(key_data["publicKey"]) > 40

        sub_resp = await client.post(
            f"/api/dashboard/{guild.id}/push/subscribe",
            cookies={SESSION_COOKIE_NAME: cookie_val},
            json={
                "csrf_token": sess.csrf_token,
                "subscription": {
                    "endpoint": "https://fcm.googleapis.com/fcm/send/abc123",
                    "keys": {"p256dh": ua_pub, "auth": auth},
                },
                "events": ["mod_call", "high_risk_cmd"],
            },
        )
        assert sub_resp.status == 200
        assert (await sub_resp.json())["events"] == ["mod_call", "high_risk_cmd"]

        subs = get_web_push_store(db).list_subscriptions(guild.id, event_type="mod_call")
        assert len(subs) == 1

        unsub_resp = await client.post(
            f"/api/dashboard/{guild.id}/push/unsubscribe",
            cookies={SESSION_COOKIE_NAME: cookie_val},
            json={
                "csrf_token": sess.csrf_token,
                "endpoint": "https://fcm.googleapis.com/fcm/send/abc123",
            },
        )
        assert unsub_resp.status == 200
        assert get_web_push_store(db).list_subscriptions(guild.id) == []
    db.close()


# ---------------------------------------------------------------------------
# 7. Automated SQLite Backups & Docker Entrypoint
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sqlite_backups_create_verify_and_prune(tmp_path: Path) -> None:
    bot, db, _guild = _make_fake_bot(tmp_path)
    db.set_meta("backup_sentinel", "vector-ok")
    bdir = tmp_path / "backups"

    b1 = create_sqlite_backup(db, backup_dir=bdir, retention_count=2, label="one")
    b2 = create_sqlite_backup(db, backup_dir=bdir, retention_count=2, label="two")
    b3 = create_sqlite_backup(db, backup_dir=bdir, retention_count=2, label="three")
    assert b1["size_bytes"] > 0 and b2["size_bytes"] > 0 and b3["size_bytes"] > 0

    listed = list_sqlite_backups(bdir)
    assert len(listed) == 2  # retention pruned oldest

    # Decompress newest backup and verify SQLite integrity + sentinel value
    restored_path = tmp_path / "restored.db"
    with gzip.open(listed[0]["path"], "rb") as gz_in:
        restored_path.write_bytes(gz_in.read())
    conn = sqlite3.connect(str(restored_path))
    row = conn.execute("SELECT value FROM bot_meta WHERE key = 'backup_sentinel'").fetchone()
    conn.close()
    assert row is not None and row[0] == "vector-ok"

    # Reject path traversal on delete
    assert delete_sqlite_backup(bdir, "../bot.db") is False
    assert delete_sqlite_backup(bdir, listed[0]["filename"]) is True

    # Scheduled tick skips because a backup was just taken
    assert await run_scheduled_backup_tick(bot) is None
    db.close()


def test_docker_entrypoint_exists_and_handles_puid_pgid() -> None:
    root = Path(__file__).resolve().parent.parent
    entrypoint = root / "docker-entrypoint.sh"
    assert entrypoint.is_file()
    content = entrypoint.read_text(encoding="utf-8")
    assert "PUID" in content and "PGID" in content and "gosu botuser" in content
