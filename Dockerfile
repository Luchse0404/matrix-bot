# syntax=docker/dockerfile:1
# Multi-arch image (linux/amd64, linux/arm64). All dependencies ship wheels for both.

FROM python:3.12-slim AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY matrix_bot ./matrix_bot
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install .

FROM python:3.12-slim
LABEL org.opencontainers.image.source="https://github.com/luchse0404/matrix-bot" \
      org.opencontainers.image.description="Discord-like roles for Matrix" \
      org.opencontainers.image.licenses="AGPL-3.0-or-later"
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    DATA_DIR=/data
RUN useradd --system --uid 1000 --home-dir /data --shell /usr/sbin/nologin bot \
 && mkdir -p /data && chown bot:bot /data
COPY --from=build /opt/venv /opt/venv
USER bot
VOLUME /data
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('WEB_PORT', '8080'), timeout=4)"
CMD ["matrix-bot"]
