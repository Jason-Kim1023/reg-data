# Worker image. OCR packages are installed even though the current fixtures are born-digital.
FROM python:3.12-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
        tesseract-ocr \
        ocrmypdf \
        ghostscript \
        qpdf \
        pngquant \
        unpaper \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
COPY policy ./policy
COPY specs ./specs
COPY migrations ./migrations
COPY alembic.ini ./
RUN pip install --no-cache-dir .

# Fixtures are mounted at runtime; live FCC access stays off unless REGINTEL_LIVE_HTTP=1.
ENV AGENT_RUNTIME=fixture \
    REGINTEL_HISTORY_MODE=sample \
    REGINTEL_LIVE_HTTP=0 \
    PYTHONUNBUFFERED=1

ENTRYPOINT ["regintel"]
CMD ["onboard", "--fixtures", "--confirm-sample-backfill"]
