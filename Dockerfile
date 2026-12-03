# RegLens container: Streamlit UI (default) or CLI. Base image pinned by digest
# (python:3.13-slim-bookworm, looked up 2026-12-03). No data or secrets are baked in:
# mount data/ and pass GEMINI_API_KEY / QUESTION_HASH_KEY as environment variables at run time.
FROM python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/app/data

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY pyproject.toml README.md ./
COPY src/ src/
RUN pip install --no-cache-dir --no-deps . \
    && useradd --create-home --uid 10001 reglens \
    && mkdir -p /app/data && chown reglens /app/data

USER reglens
EXPOSE 8501
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8501/_stcore/health', timeout=4)"

# 0.0.0.0 inside the container only; publish to localhost: docker run -p 127.0.0.1:8501:8501 ...
CMD ["streamlit", "run", "src/reglens/ui.py", "--server.address=0.0.0.0", "--server.port=8501",      "--server.enableXsrfProtection=true", "--server.enableCORS=true",      "--browser.gatherUsageStats=false"]
