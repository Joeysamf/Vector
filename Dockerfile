FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

ARG GIT_COMMIT_SHA=""
ARG GIT_COMMIT_MESSAGE=""
ENV GIT_COMMIT_SHA=${GIT_COMMIT_SHA} \
    GIT_COMMIT_MESSAGE=${GIT_COMMIT_MESSAGE}

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl gosu \
    && rm -rf /var/lib/apt/lists/*

COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

WORKDIR /app

COPY pyproject.toml README.md LICENSE.md ./
COPY bot.py ./
COPY erlc_bot ./erlc_bot
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

RUN chmod +x /usr/local/bin/docker-entrypoint.sh \
    && pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -e . "yt-dlp[default]"

RUN useradd --create-home --shell /usr/sbin/nologin botuser \
    && mkdir -p /app/data/backups /app/data/transcripts/assets /app/data/uploads \
    && chown -R botuser:botuser /app

EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS http://127.0.0.1:${DASHBOARD_PORT:-8787}/health || exit 1

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD ["erlc-bot"]
