# HR Policy Assistant - application image (Stage 12: multi-stage).
# The same Python version here and in CI (.github/workflows).

# ---- build: dependencies and the BM25 model --------------------------------------------------
FROM python:3.12-slim AS build

COPY --from=ghcr.io/astral-sh/uv:0.11.19 /uv /uvx /bin/
ENV UV_LINK_MODE=copy \
    UV_COMPILE_BYTECODE=1 \
    VIRTUAL_ENV=/opt/venv \
    FASTEMBED_CACHE_PATH=/opt/fastembed

WORKDIR /app
COPY requirements.txt .
RUN uv venv /opt/venv && uv pip install --no-cache -r requirements.txt
# Downloaded at build time: instances start without reaching the model hub.
RUN /opt/venv/bin/python -c "from fastembed import SparseTextEmbedding; SparseTextEmbedding('Qdrant/bm25')"

# ---- runtime --------------------------------------------------------------------------------
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:$PATH \
    FASTEMBED_CACHE_PATH=/opt/fastembed \
    PORT=8080

RUN useradd --create-home --uid 1000 appuser

WORKDIR /app
COPY --from=build /opt/venv /opt/venv
COPY --from=build --chown=appuser:appuser /opt/fastembed /opt/fastembed
COPY hr_assistant ./hr_assistant
COPY data ./data

RUN mkdir -p /app/logs /app/uploads && chown appuser:appuser /app/logs /app/uploads
USER appuser

EXPOSE 8080

# Liveness only (no dependency calls), so a slow database never restarts the container.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8080\")}/api/health', timeout=3)" || exit 1

# The caller's address behind a load balancer comes from TRUSTED_PROXY_HOPS (the app), not
# from uvicorn's proxy headers.
CMD ["sh", "-c", "exec uvicorn hr_assistant.api.main:create_app --factory --host 0.0.0.0 --port ${PORT:-8080} --no-proxy-headers"]
