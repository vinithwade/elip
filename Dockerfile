FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    PIP_NO_CACHE_DIR=1

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir -e .

COPY db ./db
COPY scripts ./scripts
RUN chmod +x scripts/*.sh 2>/dev/null || true

# Run as a non-root user. The storage directory is writable by that user, and the
# container filesystem is otherwise read-only at build time.
RUN useradd --create-home --uid 10001 vela \
    && mkdir -p /app/.data/storage \
    && chown -R vela:vela /app
USER vela

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health')"

CMD ["uvicorn", "vela.main:app", "--host", "0.0.0.0", "--port", "8000"]
