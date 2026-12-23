# koyracloud control plane — single container serving API + built React SPA.
# Build from the REPO ROOT:  docker build -f control-plane/Dockerfile -t koyracloud .
#
# Every base is pinned by digest; Dependabot (.github/dependabot.yml) moves the
# pins. No `RUN --mount`, so the legacy builder (docker without buildx) still
# builds this file.
FROM node:22-slim@sha256:c88745c2d38bc82ba20d2bdfdb18423b1d2b8968dbcfc6dbae140044ed14b31e AS web
WORKDIR /web
COPY web/package.json web/package-lock.json* ./
RUN npm ci
COPY web/ ./
# Optional: bake a Google Analytics 4 gtag into the prerendered marketing pages
# (empty => no analytics; the dashboard never gets it).
ARG KOYRA_GA_MEASUREMENT_ID=""
ENV KOYRA_GA_MEASUREMENT_ID=$KOYRA_GA_MEASUREMENT_ID
# Optional: Payload CMS base URL for blog posts at build time (empty => local
# web/src/posts only; Payload down at build time falls back to local too).
ARG PAYLOAD_URL=""
ENV PAYLOAD_URL=$PAYLOAD_URL
RUN npm run build

# Sources of two static binaries, as stages so Dependabot can see the pins.
FROM docker:29.10.2-cli@sha256:cc8dfc3346c62e18fef4a763004e6a4a09edbe23c2796b5a531bc416fea27439 AS docker-cli
FROM ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f AS uv

FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS base

# Python deps from uv.lock (the versions CI tests), into /app/.venv. Deps come
# before the source, so a code change does not reinstall them.
FROM base AS venv
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/app/.venv UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 UV_NO_CACHE=1
WORKDIR /src
COPY control-plane/pyproject.toml control-plane/uv.lock ./
RUN uv sync --locked --no-install-project
COPY control-plane/koyracloud ./koyracloud
RUN uv sync --locked --no-editable

FROM base
# git: clone consumer repos. docker CLI: drive the swarm via the mounted socket
# (client only — no daemon, no plugins). pip goes: the venv is built by uv and
# nothing installs packages at run time.
# CI passes the current week, so its layer cache cannot hold back Debian fixes.
ARG APT_WEEK=""
RUN set -eux; : "packages as of week ${APT_WEEK:-unset}"; \
    apt-get update; \
    apt-get install -y --no-install-recommends git ca-certificates; \
    git config --system --add safe.directory '*'; \
    python -m pip uninstall -y pip; \
    apt-get clean; rm -rf /var/lib/apt/lists/*
COPY --from=docker-cli /usr/local/bin/docker /usr/local/bin/docker
WORKDIR /app
COPY --from=venv /app/.venv /app/.venv
COPY --from=web /web/dist /app/web/dist
# The venv comes first on PATH, so `python`, `uvicorn` and `koyra` are its own.
ENV PATH=/app/.venv/bin:$PATH KOYRA_WEB_DIST=/app/web/dist
EXPOSE 8000
CMD ["uvicorn", "koyracloud.main:app", "--host", "0.0.0.0", "--port", "8000"]
