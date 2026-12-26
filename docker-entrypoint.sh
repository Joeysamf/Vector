#!/bin/sh
set -eu

PUID="${PUID:-1000}"
PGID="${PGID:-1000}"

if [ "$(id -u)" = "0" ]; then
    # Align botuser's UID/GID with host bind mounts when requested.
    current_uid="$(id -u botuser)"
    current_gid="$(id -g botuser)"

    if [ "$current_gid" != "$PGID" ]; then
        groupmod -o -g "$PGID" botuser
    fi
    if [ "$current_uid" != "$PUID" ]; then
        usermod -o -u "$PUID" botuser
    fi

    mkdir -p /app/data/backups /app/data/transcripts/assets /app/data/uploads
    chown -R "${PUID}:${PGID}" /app/data 2>/dev/null || true
    if [ -e /app/guilds.json ]; then
        chown "${PUID}:${PGID}" /app/guilds.json 2>/dev/null || true
    fi
    chown "${PUID}:${PGID}" /app 2>/dev/null || true

    exec gosu botuser "$@"
fi

exec "$@"
