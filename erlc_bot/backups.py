"""Automated online SQLite backups (.backup() + gzip + retention + optional webhook upload)."""

from __future__ import annotations

import gzip
import logging
import os
import shutil
import sqlite3
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiohttp

from erlc_bot.utils import safe_http_url

if TYPE_CHECKING:
    from erlc_bot.database import BotDatabase

logger = logging.getLogger(__name__)

META_LAST_BACKUP_TS = "sqlite_backup_last_ts"
DEFAULT_BACKUP_INTERVAL_HOURS = 24
DEFAULT_BACKUP_RETENTION_COUNT = 14
DISCORD_WEBHOOK_MAX_BYTES = 7_500_000  # stay safely under 8 MiB webhook limit


def resolve_backup_dir(db_path: Path) -> Path:
    env_dir = os.getenv("BACKUP_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return db_path.parent / "backups"


def resolve_backup_interval_seconds() -> float:
    raw = os.getenv("BACKUP_INTERVAL_HOURS", str(DEFAULT_BACKUP_INTERVAL_HOURS)).strip()
    try:
        hours = max(1.0, float(raw))
    except ValueError:
        hours = float(DEFAULT_BACKUP_INTERVAL_HOURS)
    return hours * 3600.0


def resolve_backup_retention() -> int:
    raw = os.getenv("BACKUP_RETENTION_COUNT", str(DEFAULT_BACKUP_RETENTION_COUNT)).strip()
    try:
        return max(1, min(365, int(raw)))
    except ValueError:
        return DEFAULT_BACKUP_RETENTION_COUNT


def create_sqlite_backup(
    db: BotDatabase,
    *,
    backup_dir: Path | None = None,
    retention_count: int | None = None,
    label: str = "",
) -> dict[str, Any]:
    """Create a crash-safe gzip-compressed SQLite backup using ``Connection.backup()``."""
    target_dir = backup_dir or resolve_backup_dir(db.path)
    target_dir.mkdir(parents=True, exist_ok=True)
    keep = retention_count if retention_count is not None else resolve_backup_retention()

    now = time.time()
    stamp = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y%m%d-%H%M%S")
    suffix = f"-{label.strip()[:24]}" if label.strip() else ""
    safe_suffix = "".join(ch for ch in suffix if ch.isalnum() or ch in {"-", "_"})
    filename = f"bot-{stamp}{safe_suffix}.db.gz"
    dest_path = target_dir / filename

    tmp_fd, tmp_db_name = tempfile.mkstemp(prefix="vector-bak-", suffix=".db", dir=str(target_dir))
    os.close(tmp_fd)
    tmp_db_path = Path(tmp_db_name)
    tmp_gz_path = target_dir / f".{filename}.tmp"

    try:
        with db._lock:
            dst_conn = sqlite3.connect(str(tmp_db_path))
            try:
                db._conn.backup(dst_conn)
            finally:
                dst_conn.close()

        with tmp_db_path.open("rb") as src_f, gzip.open(tmp_gz_path, "wb", compresslevel=6) as gz_f:
            shutil.copyfileobj(src_f, gz_f)

        tmp_gz_path.replace(dest_path)
    finally:
        tmp_db_path.unlink(missing_ok=True)
        tmp_gz_path.unlink(missing_ok=True)

    pruned = prune_old_backups(target_dir, retention_count=keep)
    size_bytes = dest_path.stat().st_size if dest_path.is_file() else 0
    db.set_meta(META_LAST_BACKUP_TS, str(now))
    logger.info(
        "Created SQLite backup %s (%d bytes, pruned %d old backup(s)).",
        dest_path.name,
        size_bytes,
        pruned,
    )
    return {
        "filename": dest_path.name,
        "path": str(dest_path),
        "size_bytes": size_bytes,
        "created_at": now,
        "pruned": pruned,
    }


def list_sqlite_backups(db_or_dir: BotDatabase | Path) -> list[dict[str, Any]]:
    target_dir = db_or_dir if isinstance(db_or_dir, Path) else resolve_backup_dir(db_or_dir.path)
    if not target_dir.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for p in target_dir.glob("bot-*.db.gz"):
        if not p.is_file():
            continue
        st = p.stat()
        items.append(
            {
                "filename": p.name,
                "path": str(p),
                "size_bytes": int(st.st_size),
                "created_at": float(st.st_mtime),
            }
        )
    items.sort(key=lambda item: (item["created_at"], item["filename"]), reverse=True)
    return items


def prune_old_backups(backup_dir: Path, *, retention_count: int = DEFAULT_BACKUP_RETENTION_COUNT) -> int:
    backups = list_sqlite_backups(backup_dir)
    keep = max(1, int(retention_count))
    removed = 0
    for old in backups[keep:]:
        try:
            Path(old["path"]).unlink(missing_ok=True)
            removed += 1
        except OSError:
            logger.debug("Could not prune backup %s", old["filename"], exc_info=True)
    return removed


def delete_sqlite_backup(db_or_dir: BotDatabase | Path, filename: str) -> bool:
    if not filename or "/" in filename or "\\" in filename or ".." in filename or not filename.endswith(".db.gz"):
        return False
    target_dir = (
        db_or_dir if isinstance(db_or_dir, Path) else resolve_backup_dir(db_or_dir.path)
    ).resolve()
    target = (target_dir / filename).resolve()
    try:
        target.relative_to(target_dir)
    except ValueError:
        return False
    if not target.is_file():
        return False
    target.unlink(missing_ok=True)
    return True


async def upload_backup_to_webhook(
    backup_info: dict[str, Any],
    *,
    webhook_url: str | None = None,
) -> bool:
    """Optionally upload a compressed SQLite backup to ``BACKUP_WEBHOOK_URL``."""
    url = safe_http_url(webhook_url or os.getenv("BACKUP_WEBHOOK_URL", ""))
    if not url:
        return False
    path = Path(backup_info["path"])
    if not path.is_file():
        return False
    size = path.stat().st_size
    if size > DISCORD_WEBHOOK_MAX_BYTES:
        logger.warning(
            "Skipping backup webhook upload for %s (%d bytes exceeds Discord limit).",
            path.name,
            size,
        )
        return False

    form = aiohttp.FormData()
    form.add_field(
        "payload_json",
        (
            '{"content":"🗄️ **Vector SQLite Backup** — `'
            + path.name
            + f"` ({size / 1024:.1f} KiB)\"}}"
        ),
        content_type="application/json",
    )
    form.add_field(
        "file",
        path.read_bytes(),
        filename=path.name,
        content_type="application/gzip",
    )
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as sess:
            async with sess.post(url, data=form) as resp:
                return 200 <= resp.status < 300
    except Exception:
        logger.warning("Backup webhook upload failed for %s", path.name, exc_info=True)
        return False


async def run_scheduled_backup_tick(bot: Any) -> dict[str, Any] | None:
    """Create a scheduled SQLite backup if ``BACKUP_INTERVAL_HOURS`` has elapsed."""
    if os.getenv("SQLITE_BACKUPS_ENABLED", "1").strip() == "0":
        return None
    db = getattr(bot, "db", None)
    if db is None or not hasattr(db, "_conn"):
        return None
    raw_last = await db.run(db.get_meta, META_LAST_BACKUP_TS)
    try:
        last_ts = float(raw_last) if raw_last else 0.0
    except ValueError:
        last_ts = 0.0
    if (time.time() - last_ts) < resolve_backup_interval_seconds():
        return None

    info = await db.run(create_sqlite_backup, db)
    if os.getenv("BACKUP_WEBHOOK_URL", "").strip():
        await upload_backup_to_webhook(info)
    return info
