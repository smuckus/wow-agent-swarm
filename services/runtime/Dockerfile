# Base WoW client runtime image used by the viewer and future runtime services.
# Proprietary game client files are mounted read-only at runtime and are never
# copied into this image (R24).
FROM ghcr.io/astral-sh/uv:0.11.28@sha256:0f36cb9361a3346885ca3677e3767016687b5a170c1a6b88465ec14aefec90aa AS uv

FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app
COPY --from=uv /uv /uvx /bin/
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev \
    && groupadd --gid 1000 wowswarm \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin wowswarm \
    && mkdir -p /config /data \
    && chown wowswarm:wowswarm /config /data

USER 1000:1000
ENTRYPOINT ["/app/.venv/bin/wowswarm"]
CMD ["--help"]
