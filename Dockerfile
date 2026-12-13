FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

LABEL org.opencontainers.image.source="https://github.com/numenbit/calmcards"

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1

COPY pyproject.toml uv.lock .python-version ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

COPY src/ src/
COPY templates/ templates/
COPY static/ static/
COPY docs/ docs/
COPY scripts/entrypoint.sh scripts/entrypoint.sh

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev \
    && chmod +x /app/scripts/entrypoint.sh

RUN groupadd --gid 1000 calmcards \
    && useradd --uid 1000 --gid 1000 --create-home --shell /bin/bash calmcards \
    && mkdir -p /data \
    && chown -R calmcards:calmcards /app /data

USER calmcards

RUN uv run --no-sync calmcards --version

EXPOSE 5000

ENTRYPOINT ["/app/scripts/entrypoint.sh"]
