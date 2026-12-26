"""PWA Web Push Notifications (RFC 8291 aes128gcm + RFC 8292 VAPID ES256)."""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import os
import secrets
import sqlite3
import struct
import time
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, utils
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from erlc_bot.utils import is_bot_owner

if TYPE_CHECKING:
    from erlc_bot.dashboard import TicketDashboardServer
    from erlc_bot.database import BotDatabase

logger = logging.getLogger(__name__)

PUSH_EVENT_TYPES: dict[str, tuple[str, str]] = {
    "high_risk_cmd": ("High-Risk ER:LC Commands", "Alerts when :ban, :shutdown, :admin, or similar commands run in-game."),
    "mod_call": ("New Mod Calls", "Instant notification whenever a player calls !mod in-game."),
    "new_ticket": ("New Support Tickets", "Alerts when a member opens a new Discord support ticket."),
    "low_staff": ("Low Staff Ratio Alerts", "Alerts when player count is high and online staff drops below threshold."),
    "flagged_join": ("Flagged Player Joins", "Alerts when a player with a flagged moderation case joins your server."),
    "ban_appeal": ("New Ban Appeals", "Alerts when a player submits a ban appeal via your web portal."),
}

DEFAULT_PUSH_EVENTS: tuple[str, ...] = tuple(PUSH_EVENT_TYPES.keys())

META_VAPID_PRIVATE_PEM = "web_push_vapid_private_pem"
META_VAPID_PUBLIC_B64 = "web_push_vapid_public_b64"


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(raw: str) -> bytes:
    cleaned = raw.strip()
    pad = "=" * ((4 - len(cleaned) % 4) % 4)
    return base64.urlsafe_b64decode(cleaned + pad)


def generate_vapid_keypair() -> tuple[str, str]:
    """Generate a fresh P-256 VAPID keypair returning ``(private_pem, public_b64url)``."""
    private_key = ec.generate_private_key(ec.SECP256R1())
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    public_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    return private_pem, _b64url_encode(public_bytes)


def _load_vapid_private_key(raw: str) -> ec.EllipticCurvePrivateKey:
    cleaned = raw.strip()
    if "BEGIN" in cleaned:
        loaded = serialization.load_pem_private_key(cleaned.encode("utf-8"), password=None)
        if not isinstance(loaded, ec.EllipticCurvePrivateKey):
            raise ValueError("VAPID private key must be an EC P-256 key")
        return loaded
    # Support raw 32-byte base64url private scalar (common in VAPID env vars)
    scalar_bytes = _b64url_decode(cleaned)
    private_value = int.from_bytes(scalar_bytes, "big")
    return ec.derive_private_key(private_value, ec.SECP256R1())


def build_vapid_headers(
    endpoint: str,
    *,
    private_key_raw: str,
    public_key_b64: str,
    subject: str = "mailto:admin@vector.joeysamf.dev",
    ttl_seconds: int = 12 * 3600,
) -> dict[str, str]:
    """Build RFC 8292 ``Authorization: vapid t=..., k=...`` header for *endpoint*."""
    parsed = urlsplit(endpoint)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("Invalid push subscription endpoint URL")
    aud = f"{parsed.scheme}://{parsed.netloc}"

    header = _b64url_encode(
        json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode("utf-8")
    )
    claims = _b64url_encode(
        json.dumps(
            {
                "aud": aud,
                "exp": int(time.time()) + max(60, min(int(ttl_seconds), 86400)),
                "sub": subject,
            },
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signing_input = f"{header}.{claims}".encode("ascii")
    private_key = _load_vapid_private_key(private_key_raw)
    der_sig = private_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    r_val, s_val = utils.decode_dss_signature(der_sig)
    raw_sig = r_val.to_bytes(32, "big") + s_val.to_bytes(32, "big")
    jwt_token = f"{header}.{claims}.{_b64url_encode(raw_sig)}"
    return {
        "Authorization": f"vapid t={jwt_token}, k={public_key_b64.strip()}",
    }


def encrypt_web_push_payload(
    plaintext: bytes,
    *,
    p256dh_b64: str,
    auth_b64: str,
    record_size: int = 4096,
) -> bytes:
    """Encrypt *plaintext* per RFC 8291 (``aes128gcm`` content encoding)."""
    ua_pub_bytes = _b64url_decode(p256dh_b64)
    auth_secret = _b64url_decode(auth_b64)
    if len(ua_pub_bytes) != 65 or ua_pub_bytes[0] != 0x04:
        raise ValueError("Invalid subscriber p256dh public key")
    if len(auth_secret) != 16:
        raise ValueError("Invalid subscriber auth secret")

    ua_public = ec.EllipticCurvePublicKey.from_encoded_point(
        ec.SECP256R1(), ua_pub_bytes
    )
    as_private = ec.generate_private_key(ec.SECP256R1())
    as_pub_bytes = as_private.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    ecdh_secret = as_private.exchange(ec.ECDH(), ua_public)

    key_info = b"WebPush: info\x00" + ua_pub_bytes + as_pub_bytes
    ikm = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=auth_secret,
        info=key_info,
    ).derive(ecdh_secret)

    salt = secrets.token_bytes(16)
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

    padded = plaintext + b"\x02"
    ciphertext = AESGCM(cek).encrypt(nonce, padded, None)
    header = salt + struct.pack("!I", max(record_size, len(ciphertext) + 18)) + bytes([len(as_pub_bytes)]) + as_pub_bytes
    return header + ciphertext


def init_web_push_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS web_push_subscriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            guild_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            endpoint TEXT NOT NULL,
            p256dh TEXT NOT NULL,
            auth TEXT NOT NULL,
            events_json TEXT NOT NULL DEFAULT '[]',
            user_agent TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            last_sent_at REAL NULL,
            failure_count INTEGER NOT NULL DEFAULT 0,
            UNIQUE(guild_id, user_id, endpoint)
        );
        CREATE INDEX IF NOT EXISTS idx_web_push_guild
            ON web_push_subscriptions(guild_id, user_id);
        """
    )
    conn.commit()


class WebPushStore:
    """SQLite-backed Web Push VAPID keypair and subscription manager."""

    def __init__(self, db: BotDatabase) -> None:
        self.db = db
        with self.db._lock:
            init_web_push_tables(self.db._conn)

    def get_or_create_vapid_keys(self) -> tuple[str, str, str]:
        """Return ``(private_key_raw, public_key_b64, subject)``."""
        env_pub = os.getenv("VAPID_PUBLIC_KEY", "").strip()
        env_priv = os.getenv("VAPID_PRIVATE_KEY", "").strip()
        subject = (
            os.getenv("VAPID_SUBJECT", "").strip()
            or os.getenv("DASHBOARD_BASE_URL", "").strip()
            or "mailto:admin@vector.joeysamf.dev"
        )
        if not subject.startswith(("mailto:", "https://")):
            subject = "mailto:admin@vector.joeysamf.dev"
        if env_pub and env_priv:
            return env_priv, env_pub, subject

        priv = self.db.get_meta(META_VAPID_PRIVATE_PEM)
        pub = self.db.get_meta(META_VAPID_PUBLIC_B64)
        if priv and pub:
            return priv, pub, subject

        new_priv, new_pub = generate_vapid_keypair()
        self.db.set_meta(META_VAPID_PRIVATE_PEM, new_priv)
        self.db.set_meta(META_VAPID_PUBLIC_B64, new_pub)
        return new_priv, new_pub, subject

    def upsert_subscription(
        self,
        *,
        guild_id: int,
        user_id: int,
        endpoint: str,
        p256dh: str,
        auth: str,
        events: list[str],
        user_agent: str = "",
    ) -> dict[str, Any]:
        cleaned_events = [e for e in events if e in PUSH_EVENT_TYPES]
        if not cleaned_events:
            cleaned_events = list(DEFAULT_PUSH_EVENTS)
        now = time.time()
        with self.db._lock:
            self.db._conn.execute(
                """
                INSERT INTO web_push_subscriptions (
                    guild_id, user_id, endpoint, p256dh, auth,
                    events_json, user_agent, created_at, updated_at, failure_count
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                ON CONFLICT(guild_id, user_id, endpoint) DO UPDATE SET
                    p256dh = excluded.p256dh,
                    auth = excluded.auth,
                    events_json = excluded.events_json,
                    user_agent = excluded.user_agent,
                    updated_at = excluded.updated_at,
                    failure_count = 0
                """,
                (
                    int(guild_id),
                    int(user_id),
                    endpoint.strip(),
                    p256dh.strip(),
                    auth.strip(),
                    json.dumps(cleaned_events),
                    user_agent[:200],
                    now,
                    now,
                ),
            )
            self.db._conn.commit()
        return {
            "guild_id": int(guild_id),
            "user_id": int(user_id),
            "endpoint": endpoint.strip(),
            "events": cleaned_events,
        }

    def delete_subscription(
        self,
        guild_id: int,
        user_id: int,
        *,
        endpoint: str | None = None,
    ) -> int:
        with self.db._lock:
            if endpoint:
                cur = self.db._conn.execute(
                    "DELETE FROM web_push_subscriptions WHERE guild_id = ? AND user_id = ? AND endpoint = ?",
                    (int(guild_id), int(user_id), endpoint.strip()),
                )
            else:
                cur = self.db._conn.execute(
                    "DELETE FROM web_push_subscriptions WHERE guild_id = ? AND user_id = ?",
                    (int(guild_id), int(user_id)),
                )
            self.db._conn.commit()
            return int(cur.rowcount)

    def delete_by_id(self, sub_id: int) -> None:
        with self.db._lock:
            self.db._conn.execute(
                "DELETE FROM web_push_subscriptions WHERE id = ?", (int(sub_id),)
            )
            self.db._conn.commit()

    def mark_delivery_result(self, sub_id: int, *, ok: bool) -> None:
        now = time.time()
        with self.db._lock:
            if ok:
                self.db._conn.execute(
                    "UPDATE web_push_subscriptions SET last_sent_at = ?, failure_count = 0 WHERE id = ?",
                    (now, int(sub_id)),
                )
            else:
                self.db._conn.execute(
                    "UPDATE web_push_subscriptions SET failure_count = failure_count + 1 WHERE id = ?",
                    (int(sub_id),),
                )
                self.db._conn.execute(
                    "DELETE FROM web_push_subscriptions WHERE id = ? AND failure_count >= 5",
                    (int(sub_id),),
                )
            self.db._conn.commit()

    def list_subscriptions(
        self,
        guild_id: int,
        *,
        user_id: int | None = None,
        event_type: str | None = None,
    ) -> list[dict[str, Any]]:
        where = ["guild_id = ?"]
        params: list[Any] = [int(guild_id)]
        if user_id is not None:
            where.append("user_id = ?")
            params.append(int(user_id))
        with self.db._lock:
            rows = self.db._conn.execute(
                f"SELECT * FROM web_push_subscriptions WHERE {' AND '.join(where)} ORDER BY updated_at DESC",
                params,
            ).fetchall()
        results: list[dict[str, Any]] = []
        for row in rows:
            try:
                events = json.loads(row["events_json"] or "[]")
                if not isinstance(events, list):
                    events = []
            except json.JSONDecodeError:
                events = []
            if event_type and event_type not in events:
                continue
            results.append(
                {
                    "id": int(row["id"]),
                    "guild_id": int(row["guild_id"]),
                    "user_id": int(row["user_id"]),
                    "endpoint": str(row["endpoint"]),
                    "p256dh": str(row["p256dh"]),
                    "auth": str(row["auth"]),
                    "events": [str(e) for e in events],
                    "updated_at": float(row["updated_at"]),
                    "last_sent_at": row["last_sent_at"],
                }
            )
        return results


_STORE_ATTR = "_web_push_store"


def get_web_push_store(bot_or_db: Any) -> WebPushStore:
    db = getattr(bot_or_db, "db", bot_or_db)
    existing = getattr(db, _STORE_ATTR, None)
    if isinstance(existing, WebPushStore):
        return existing
    store = WebPushStore(db)
    setattr(db, _STORE_ATTR, store)
    return store


async def send_web_push_notification(
    sub: dict[str, Any],
    payload: dict[str, Any],
    *,
    private_key_raw: str,
    public_key_b64: str,
    subject: str,
    urgency: str = "normal",
    session: aiohttp.ClientSession | None = None,
) -> tuple[bool, int]:
    """Encrypt and POST a single Web Push notification. Returns ``(ok, http_status)``."""
    raw_bytes = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    encrypted = encrypt_web_push_payload(
        raw_bytes,
        p256dh_b64=sub["p256dh"],
        auth_b64=sub["auth"],
    )
    headers = build_vapid_headers(
        sub["endpoint"],
        private_key_raw=private_key_raw,
        public_key_b64=public_key_b64,
        subject=subject,
    )
    headers.update(
        {
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "TTL": "86400",
            "Urgency": urgency if urgency in {"very-low", "low", "normal", "high"} else "normal",
        }
    )

    owns_session = session is None
    http = session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10))
    try:
        async with http.post(sub["endpoint"], data=encrypted, headers=headers) as resp:
            ok = 200 <= resp.status < 300
            return ok, int(resp.status)
    finally:
        if owns_session:
            await http.close()


async def dispatch_push_event(
    bot: Any,
    guild_id: int | str,
    *,
    event_type: str,
    title: str,
    body: str,
    url: str = "/dashboard",
    tag: str | None = None,
    urgency: str = "high",
    user_id: int | None = None,
) -> int:
    """Dispatch a Web Push notification to all subscribed staff for *guild_id* and *event_type*."""
    db = getattr(bot, "db", None)
    if db is None or not hasattr(db, "_conn"):
        return 0
    if os.getenv("PYTEST_CURRENT_TEST") and os.getenv("VECTOR_ALLOW_PUSH_IN_TESTS") != "1":
        return 0
    try:
        gid = int(guild_id)
        store = get_web_push_store(db)
        subs = await db.run(
            store.list_subscriptions,
            gid,
            user_id=user_id,
            event_type=(None if event_type == "test" else event_type),
        )
        if not subs:
            return 0
        priv, pub, subject = await db.run(store.get_or_create_vapid_keys)
        payload = {
            "title": title[:120],
            "body": body[:240],
            "url": url if url.startswith("/") else "/dashboard",
            "tag": tag or f"vector-{event_type}-{gid}",
            "icon": "/assets/icon-192.png",
            "badge": "/assets/icon-192.png",
            "timestamp": int(time.time() * 1000),
        }
        sent = 0
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as http:
            for sub in subs:
                try:
                    ok, status = await send_web_push_notification(
                        sub,
                        payload,
                        private_key_raw=priv,
                        public_key_b64=pub,
                        subject=subject,
                        urgency=urgency,
                        session=http,
                    )
                    if ok:
                        sent += 1
                        await db.run(store.mark_delivery_result, sub["id"], ok=True)
                    elif status in {404, 410}:
                        await db.run(store.delete_by_id, sub["id"])
                    else:
                        await db.run(store.mark_delivery_result, sub["id"], ok=False)
                except Exception:
                    logger.debug("Web Push delivery failed for sub %s", sub["id"], exc_info=True)
                    await db.run(store.mark_delivery_result, sub["id"], ok=False)
        return sent
    except Exception:
        logger.debug("dispatch_push_event(%s) failed for guild %s", event_type, guild_id, exc_info=True)
        return 0


def schedule_push_event(
    bot: Any,
    guild_id: int | str,
    *,
    event_type: str,
    title: str,
    body: str,
    url: str = "/dashboard",
    tag: str | None = None,
    urgency: str = "high",
) -> None:
    """Fire-and-forget wrapper that schedules ``dispatch_push_event`` on the running loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(
        dispatch_push_event(
            bot,
            guild_id,
            event_type=event_type,
            title=title,
            body=body,
            url=url,
            tag=tag,
            urgency=urgency,
        )
    )
    bg = getattr(bot, "_background_tasks", None)
    if isinstance(bg, set):
        bg.add(task)
        task.add_done_callback(bg.discard)


def render_push_notifications_card(guild_id: int, csrf_token: str) -> str:
    """Render the interactive PWA Web Push subscription card for the server Overview."""
    checkboxes: list[str] = []
    for key, (label, desc) in PUSH_EVENT_TYPES.items():
        checkboxes.append(
            f"""
            <label style="display:flex;align-items:flex-start;gap:10px;padding:8px 10px;border-radius:10px;background:rgba(255,255,255,0.03);border:1px solid var(--border);cursor:pointer;">
              <input type="checkbox" name="push_event" value="{key}" checked style="margin-top:3px;">
              <span>
                <span style="display:block;font-weight:600;font-size:13px;">{label}</span>
                <span class="muted" style="display:block;font-size:12px;">{desc}</span>
              </span>
            </label>
            """
        )

    return f"""
    <div class="card" id="vector-push-card" data-guild-id="{guild_id}" data-csrf="{csrf_token}" style="margin-top:16px;">
      <div style="display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px;margin-bottom:10px;">
        <div>
          <div class="card-title" style="margin:0;">🔔 PWA Push Notifications</div>
          <div class="muted" style="font-size:13px;margin-top:3px;">Receive instant browser &amp; mobile PWA alerts for high-risk ER:LC commands, mod calls, tickets, and appeals.</div>
        </div>
        <span class="pill" id="vp-status-pill">Checking…</span>
      </div>
      <div id="vp-events-grid" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:8px;margin-bottom:12px;">
        {"".join(checkboxes)}
      </div>
      <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">
        <button type="button" class="btn btn-primary btn-sm" id="vp-enable-btn">Enable Push Alerts</button>
        <button type="button" class="btn btn-ghost btn-sm" id="vp-save-btn" hidden>Save Alert Filters</button>
        <button type="button" class="btn btn-ghost btn-sm" id="vp-test-btn" hidden>Send Test Push</button>
        <button type="button" class="btn btn-ghost btn-sm" id="vp-disable-btn" hidden>Disable</button>
        <span class="muted" id="vp-feedback" style="font-size:12px;"></span>
      </div>
    </div>
    <script>
    (() => {{
      const card = document.getElementById('vector-push-card');
      if (!card) return;
      const guildId = card.dataset.guildId;
      const csrf = card.dataset.csrf;
      const pill = document.getElementById('vp-status-pill');
      const feedback = document.getElementById('vp-feedback');
      const enableBtn = document.getElementById('vp-enable-btn');
      const saveBtn = document.getElementById('vp-save-btn');
      const testBtn = document.getElementById('vp-test-btn');
      const disableBtn = document.getElementById('vp-disable-btn');
      const boxes = () => Array.from(card.querySelectorAll('input[name="push_event"]'));

      function urlBase64ToUint8Array(base64String) {{
        const padding = '='.repeat((4 - (base64String.length % 4)) % 4);
        const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/');
        const raw = atob(base64);
        const out = new Uint8Array(raw.length);
        for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
        return out;
      }}

      function selectedEvents() {{
        return boxes().filter((b) => b.checked).map((b) => b.value);
      }}

      function setUi(subscribed, events) {{
        pill.textContent = subscribed ? 'Active on this device' : 'Not enabled';
        pill.className = subscribed ? 'pill pill-open' : 'pill';
        enableBtn.hidden = subscribed;
        saveBtn.hidden = !subscribed;
        testBtn.hidden = !subscribed;
        disableBtn.hidden = !subscribed;
        if (Array.isArray(events) && events.length) {{
          const set = new Set(events);
          boxes().forEach((b) => {{ b.checked = set.has(b.value); }});
        }}
      }}

      async function refreshStatus() {{
        if (!('serviceWorker' in navigator) || !('PushManager' in window)) {{
          pill.textContent = 'Unsupported browser';
          enableBtn.disabled = true;
          return;
        }}
        try {{
          const res = await fetch(`/api/dashboard/${{guildId}}/push/status`, {{ credentials: 'same-origin' }});
          const data = await res.json();
          const reg = await navigator.serviceWorker.ready;
          const existing = await reg.pushManager.getSubscription();
          const match = existing && Array.isArray(data.subscriptions)
            ? data.subscriptions.find((s) => s.endpoint === existing.endpoint)
            : null;
          setUi(Boolean(match), match ? match.events : null);
        }} catch (_) {{
          pill.textContent = 'Unavailable';
        }}
      }}

      async function subscribeOrUpdate() {{
        feedback.textContent = 'Configuring push subscription…';
        try {{
          const perm = await Notification.requestPermission();
          if (perm !== 'granted') {{
            feedback.textContent = 'Notification permission was not granted.';
            return;
          }}
          const keyRes = await fetch('/api/push/vapid-public-key', {{ credentials: 'same-origin' }});
          const keyData = await keyRes.json();
          if (!keyData.publicKey) throw new Error('Missing VAPID public key');
          const reg = await navigator.serviceWorker.ready;
          let sub = await reg.pushManager.getSubscription();
          if (!sub) {{
            sub = await reg.pushManager.subscribe({{
              userVisibleOnly: true,
              applicationServerKey: urlBase64ToUint8Array(keyData.publicKey),
            }});
          }}
          const subJson = sub.toJSON();
          const saveRes = await fetch(`/api/dashboard/${{guildId}}/push/subscribe`, {{
            method: 'POST',
            credentials: 'same-origin',
            headers: {{ 'Content-Type': 'application/json' }},
            body: JSON.stringify({{
              csrf_token: csrf,
              subscription: subJson,
              events: selectedEvents(),
            }}),
          }});
          const saved = await saveRes.json();
          if (!saveRes.ok || !saved.ok) throw new Error(saved.error || 'Could not save subscription');
          setUi(true, saved.events);
          feedback.textContent = 'Push notifications saved for this device.';
        }} catch (err) {{
          feedback.textContent = err && err.message ? err.message : 'Could not enable push alerts.';
        }}
      }}

      enableBtn.addEventListener('click', subscribeOrUpdate);
      saveBtn.addEventListener('click', subscribeOrUpdate);

      testBtn.addEventListener('click', async () => {{
        feedback.textContent = 'Sending test notification…';
        try {{
          const res = await fetch(`/api/dashboard/${{guildId}}/push/test`, {{
            method: 'POST',
            credentials: 'same-origin',
            headers: {{ 'Content-Type': 'application/json' }},
            body: JSON.stringify({{ csrf_token: csrf }}),
          }});
          const data = await res.json();
          feedback.textContent = data.ok ? `Sent test push to ${{data.sent}} device(s).` : (data.error || 'Test failed.');
        }} catch (_) {{
          feedback.textContent = 'Network error sending test notification.';
        }}
      }});

      disableBtn.addEventListener('click', async () => {{
        feedback.textContent = 'Disabling push alerts…';
        try {{
          const reg = await navigator.serviceWorker.ready;
          const sub = await reg.pushManager.getSubscription();
          const endpoint = sub ? sub.endpoint : '';
          await fetch(`/api/dashboard/${{guildId}}/push/unsubscribe`, {{
            method: 'POST',
            credentials: 'same-origin',
            headers: {{ 'Content-Type': 'application/json' }},
            body: JSON.stringify({{ csrf_token: csrf, endpoint }}),
          }});
          if (sub) await sub.unsubscribe().catch(() => {{}});
          setUi(false, null);
          feedback.textContent = 'Push alerts disabled on this device.';
        }} catch (_) {{
          feedback.textContent = 'Could not disable push alerts.';
        }}
      }});

      refreshStatus();
    }})();
    </script>
    """


def register_web_push_routes(
    dashboard: TicketDashboardServer,
    app: web.Application,
) -> None:
    """Register PWA Web Push API endpoints on the dashboard app."""

    async def _require_staff(request: web.Request) -> tuple[Any, Any]:
        session = await dashboard._get_session_async(request)
        if session is None:
            raise web.HTTPUnauthorized(text="Login required.")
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
        is_staff, _ = await dashboard._resolve_guild_access(
            guild, session.user_id, oauth_guild
        )
        if not is_staff and not owner_override:
            raise web.HTTPForbidden(text="Staff access required.")
        return session, guild

    async def handle_vapid_public_key(request: web.Request) -> web.Response:
        store = get_web_push_store(dashboard.bot)
        _priv, pub, _subj = await dashboard.bot.db.run(store.get_or_create_vapid_keys)
        return web.json_response(
            {"publicKey": pub},
            headers={"Cache-Control": "public, max-age=3600"},
        )

    async def handle_push_status(request: web.Request) -> web.Response:
        session, guild = await _require_staff(request)
        store = get_web_push_store(dashboard.bot)
        subs = await dashboard.bot.db.run(
            store.list_subscriptions, guild.id, user_id=session.user_id
        )
        return web.json_response(
            {
                "ok": True,
                "subscriptions": [
                    {
                        "endpoint": s["endpoint"],
                        "events": s["events"],
                        "updated_at": s["updated_at"],
                    }
                    for s in subs
                ],
            },
            headers={"Cache-Control": "no-store"},
        )

    async def handle_push_subscribe(request: web.Request) -> web.Response:
        session, guild = await _require_staff(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON."}, status=400)
        if not isinstance(body, dict) or not hmac.compare_digest(
            str(body.get("csrf_token") or ""), session.csrf_token
        ):
            return web.json_response({"ok": False, "error": "Invalid CSRF token."}, status=403)

        sub = body.get("subscription")
        if not isinstance(sub, dict):
            return web.json_response({"ok": False, "error": "Missing subscription object."}, status=400)
        endpoint = str(sub.get("endpoint") or "").strip()
        raw_keys = sub.get("keys")
        keys: dict[str, Any] = raw_keys if isinstance(raw_keys, dict) else {}
        p256dh = str(keys.get("p256dh") or "").strip()
        auth = str(keys.get("auth") or "").strip()
        parsed = urlsplit(endpoint)
        if parsed.scheme != "https" or not parsed.netloc or not p256dh or not auth:
            return web.json_response({"ok": False, "error": "Invalid push subscription payload."}, status=400)

        raw_events = body.get("events")
        events = [str(e) for e in raw_events] if isinstance(raw_events, list) else list(DEFAULT_PUSH_EVENTS)
        store = get_web_push_store(dashboard.bot)
        saved = await dashboard.bot.db.run(
            store.upsert_subscription,
            guild_id=guild.id,
            user_id=session.user_id,
            endpoint=endpoint,
            p256dh=p256dh,
            auth=auth,
            events=events,
            user_agent=request.headers.get("User-Agent", ""),
        )
        return web.json_response({"ok": True, "events": saved["events"]})

    async def handle_push_unsubscribe(request: web.Request) -> web.Response:
        session, guild = await _require_staff(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON."}, status=400)
        if not isinstance(body, dict) or not hmac.compare_digest(
            str(body.get("csrf_token") or ""), session.csrf_token
        ):
            return web.json_response({"ok": False, "error": "Invalid CSRF token."}, status=403)
        endpoint = str(body.get("endpoint") or "").strip() or None
        store = get_web_push_store(dashboard.bot)
        removed = await dashboard.bot.db.run(
            store.delete_subscription, guild.id, session.user_id, endpoint=endpoint
        )
        return web.json_response({"ok": True, "removed": removed})

    async def handle_push_test(request: web.Request) -> web.Response:
        session, guild = await _require_staff(request)
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "Invalid JSON."}, status=400)
        if not isinstance(body, dict) or not hmac.compare_digest(
            str(body.get("csrf_token") or ""), session.csrf_token
        ):
            return web.json_response({"ok": False, "error": "Invalid CSRF token."}, status=403)
        sent = await dispatch_push_event(
            dashboard.bot,
            guild.id,
            event_type="test",
            title=f"Vector Push Test — {guild.name}",
            body="Your PWA push notifications are configured and working!",
            url=f"/dashboard/{guild.id}",
            tag=f"vector-test-{guild.id}",
            urgency="high",
            user_id=session.user_id,
        )
        return web.json_response({"ok": True, "sent": sent})

    app.router.add_get("/api/push/vapid-public-key", handle_vapid_public_key)
    app.router.add_get("/api/dashboard/{guild_id}/push/status", handle_push_status)
    app.router.add_post("/api/dashboard/{guild_id}/push/subscribe", handle_push_subscribe)
    app.router.add_post("/api/dashboard/{guild_id}/push/unsubscribe", handle_push_unsubscribe)
    app.router.add_post("/api/dashboard/{guild_id}/push/test", handle_push_test)
