FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PRINTERWATCH_DB=/data/printerwatch.db \
    PRINTERWATCH_PRINTERS=/config/printers.yaml \
    PRINTERWATCH_CARTRIDGES=/config/cartridges.yaml \
    PRINTERWATCH_WEB_HOST=0.0.0.0 \
    PRINTERWATCH_WEB_PORT=8090

WORKDIR /app

# Зависимости отдельным слоем: изменения кода не пересобирают их заново.
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# Пакет и package-data (printerwatch/webui/*.html из pyproject.toml).
COPY pyproject.toml README.md LICENSE ./
COPY printerwatch ./printerwatch
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

RUN pip install --no-cache-dir . \
    && useradd --create-home --uid 1000 printerwatch \
    && chmod 755 /usr/local/bin/docker-entrypoint.sh \
    && mkdir -p /data /config \
    && chown -R printerwatch:printerwatch /data /config

USER printerwatch

VOLUME ["/data", "/config"]
EXPOSE 8090

# Порт берём из окружения (в т.ч. переопределённый в compose).
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import http.client, os; c = http.client.HTTPConnection('127.0.0.1', int(os.environ.get('PRINTERWATCH_WEB_PORT') or '8090'), timeout=3); c.request('GET', '/healthz'); raise SystemExit(0 if c.getresponse().status == 200 else 1)"]

ENTRYPOINT ["docker-entrypoint.sh"]
CMD ["python", "-m", "printerwatch", "run"]
