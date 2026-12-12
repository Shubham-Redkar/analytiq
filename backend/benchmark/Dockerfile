# Isolated production-like benchmark image for M8.3.5.1 resource profiling.
# Build from backend/ context:
#   docker build -f benchmark/Dockerfile -t analytiq-bench-backend:m8351 .

FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /app

# Install uv binary cleanly from official distroless image
COPY --from=ghcr.io/astral-sh/uv:0.6.14 /uv /usr/local/bin/uv

# Copy dependency manifests first for layer caching
COPY pyproject.toml uv.lock ./

# Install locked production dependencies only (no dev tools, no editable install)
RUN uv sync --locked --no-dev --no-install-project

# Copy application source and Alembic configuration
COPY alembic.ini ./
COPY migrations ./migrations
COPY app ./app

# Create non-root runtime user and isolated storage directory
RUN useradd --create-home --shell /bin/bash appuser \
    && mkdir -p /bench_storage/uploads /bench_storage/parquet \
    && chown -R appuser:appuser /app /bench_storage

USER appuser

EXPOSE 8000

# Single Uvicorn worker, reload disabled, production-like execution
CMD ["/app/.venv/bin/uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--no-access-log"]
