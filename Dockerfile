FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PRINTERWATCH_DB=/data/printerwatch.db \
    PRINTERWATCH_PRINTERS=/config/printers.yaml \
    PRINTERWATCH_CARTRIDGES=/config/cartridges.yaml \
    PRINTERWATCH_WEB_HOST=0.0.0.0 \
    PRINTERWATCH_WEB_PORT=8090

WORKDIR /app

COPY pyproject.toml requirements.txt README.md LICENSE ./
COPY printerwatch ./printerwatch
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir . \
    && chmod +x /usr/local/bin/docker-entrypoint.sh \
    && useradd --create-home --uid 1000 printerwatch \
    && mkdir -p /data /config \
    && chown -R printerwatch:printerwatch /data /config

USER printerwatch

VOLUME ["/data", "/config"]
EXPOSE 8090

ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["python", "-m", "printerwatch", "run"]
