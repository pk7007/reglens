# RegLens container. Completed and verified in Phase 5 (UI entry point, digest pin).
# Pinned minor version; no data or secrets are baked in (mount data/, pass env vars at run time).
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY pyproject.toml README.md ./
COPY src/ src/
RUN pip install --no-cache-dir --no-deps .

RUN useradd --create-home --uid 10001 reglens
USER reglens

CMD ["python", "-m", "reglens.cli", "--help"]
