FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl gosu \
    && rm -rf /var/lib/apt/lists/*

COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

WORKDIR /app

# Install Python dependencies in a cached layer before copying app source.
# Only re-runs when pyproject.toml / README.md / LICENSE.md change.
COPY pyproject.toml README.md LICENSE.md ./
RUN mkdir -p erlc_bot && touch erlc_bot/__init__.py \
    && pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -e . "yt-dlp[default]" \
    && rm -rf erlc_bot

RUN useradd --create-home --shell /usr/sbin/nologin botuser \
    && mkdir -p /app/data/backups /app/data/transcripts/assets /app/data/uploads \
    && chown -R botuser:botuser /app

COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

# Copy application code last so code edits reuse the cached dependency layer (~5-15s rebuilds).
COPY --chown=botuser:botuser bot.py ./
COPY --chown=botuser:botuser erlc_bot ./erlc_bot

ARG GIT_COMMIT_SHA=""
ARG GIT_COMMIT_MESSAGE=""
ENV GIT_COMMIT_SHA=${GIT_COMMIT_SHA} \
    GIT_COMMIT_MESSAGE=${GIT_COMMIT_MESSAGE}

EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS http://127.0.0.1:${DASHBOARD_PORT:-8787}/health || exit 1

ENTRYPOINT ["/usr/local/bin/docker-entrypoint.sh"]
CMD ["erlc-bot"]
