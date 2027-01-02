# MORPHY FastAPI governed query engine container (non-root, no baked secrets/weights).
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MORPHY_INFERENCE_ENABLED=0

WORKDIR /app

COPY requirements.txt requirements-parquet.txt requirements-mcp.txt ./
RUN pip install --no-cache-dir -r requirements-parquet.txt -r requirements-mcp.txt

COPY app ./app

RUN groupadd --system morphy && useradd --system --gid morphy --no-create-home morphy \
    && chown -R morphy:morphy /app
USER morphy

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=2)" || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
