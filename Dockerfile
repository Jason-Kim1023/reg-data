FROM python:3.12-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
        xvfb \
        tesseract-ocr \
        ocrmypdf \
        ghostscript \
        qpdf \
        pngquant \
        unpaper \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY . /app
RUN pip install --no-cache-dir -e ".[browser]" boto3 \
    && python -m playwright install --with-deps chromium

ENV AGENT_RUNTIME=grok_cli \
    REGINTEL_BROWSER_MODE=headless_then_headed \
    REGINTEL_NOTIFY_SINK=log \
    REGINTEL_LIVE_HTTP=1 \
    REGINTEL_HISTORY_MODE=full_history \
    PYTHONUNBUFFERED=1

# The process is the worker. Headed mode starts a private Xvfb itself.
CMD ["regintel", "worker"]
