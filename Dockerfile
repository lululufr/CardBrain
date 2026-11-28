FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    CARDBRAIN_DATA_DIR=/data

COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

# Chromium + its system libraries (needs root).
RUN uv run --no-sync playwright install --with-deps chromium-headless-shell \
    && rm -rf /var/lib/apt/lists/*

COPY cardbrain ./cardbrain
RUN uv sync --frozen --no-dev

RUN useradd --create-home --uid 10001 cardbrain \
    && mkdir -p /data && chown cardbrain:cardbrain /data
USER cardbrain
VOLUME ["/data"]

EXPOSE 8000 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=3)"

CMD ["/app/.venv/bin/cardbrain"]
