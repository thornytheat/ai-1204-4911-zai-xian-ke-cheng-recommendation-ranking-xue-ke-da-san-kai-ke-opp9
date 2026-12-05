FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    COURSE_RANKER_HOST=0.0.0.0 \
    COURSE_RANKER_PORT=8000 \
    COURSE_RANKER_DB=/app/data/course_rank_ledger.sqlite3 \
    COURSE_RANKER_RECEIPT_DIR=/app/data/receipts

WORKDIR /app

COPY pyproject.toml requirements.txt ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

RUN mkdir -p /app/data/receipts

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"

CMD ["python3", "-m", "course_feed_ranker.api"]
