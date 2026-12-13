# syntax=docker/dockerfile:1
# One image, two targets: `dashboard` (the web app; also runs the seed job) and `proxy`
# (the fault proxy). Built for linux/amd64 by docker-compose.prod.yml (or linux/arm64).
#   docker build --platform linux/amd64 --target dashboard -t orderly-dashboard .
#   docker build --platform linux/amd64 --target proxy -t orderly-proxy .

FROM python:3.12-slim AS base
COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1 PYTHONPATH=/app PATH="/app/.venv/bin:$PATH"
WORKDIR /app
# Dependencies first, so code changes don't reinstall them.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY orderly ./orderly
COPY scripts ./scripts
RUN uv sync --frozen --no-dev \
 && useradd --system --uid 10001 orderly \
 && mkdir -p /data && chown orderly /data
USER orderly

FROM base AS proxy
EXPOSE 8081
CMD ["uvicorn", "orderly.fault_proxy:app", "--host", "0.0.0.0", "--port", "8081"]

FROM base AS dashboard
ENV ORDERLY_DB=/data/orderly.db
VOLUME /data
EXPOSE 8000
# One process only: the run lock lives in memory (see orderly/web/busy.py).
CMD ["uvicorn", "orderly.web.app:app", "--host", "0.0.0.0", "--port", "8000"]
