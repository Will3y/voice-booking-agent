# syntax=docker/dockerfile:1

FROM python:3.12-slim

# uv is copied from its official image: one static binary, no pip needed.
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

# Dependencies first, in their own layer: it is rebuilt only when the lock
# file changes, not on every code change.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project

COPY app ./app
COPY config ./config
COPY web ./web

# Do not run as root. /app/data holds the SQLite history file.
RUN useradd --system --no-create-home appuser \
    && mkdir -p /app/data \
    && chown appuser /app/data
USER appuser

# Cloud Run tells the container which port to listen on through $PORT.
ENV PORT=8080
EXPOSE 8080

# One worker on purpose: bookings are serialised by an in-process lock.
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT} --workers 1"]
