ARG DOCKER_LIBRARY_PREFIX=docker.io/library/
FROM ghcr.io/astral-sh/uv:0.12.15 AS uv
FROM ${DOCKER_LIBRARY_PREFIX}python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

COPY --from=uv /uv /uvx /usr/local/bin/
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY . .
RUN groupadd --system market && useradd --system --gid market --home-dir /app market \
    && mkdir -p /app/data /app/staticfiles \
    && chown -R market:market /app

USER market
EXPOSE 8000
ENTRYPOINT ["python", "scripts/container.py"]
CMD ["web"]
