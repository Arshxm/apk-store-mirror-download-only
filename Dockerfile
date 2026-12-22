FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    APP_DIR=/app DATA_DIR=/data STATE_DIR=/state PUID=1000 PGID=1000

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY stores ./stores
COPY config.py db.py downloader.py engine.py mirror.py naming.py storage.py healthcheck.py seeds.txt ./
COPY docker ./docker
COPY docker-entrypoint.sh ./

RUN sed -i 's/\r$//' docker-entrypoint.sh docker/mirror-cli \
 && chmod +x docker-entrypoint.sh docker/mirror-cli \
 && ln -s /app/docker/mirror-cli /usr/local/bin/mirror \
 && mkdir -p /data /state

# /data  : config.yaml, seeds.txt, downloads/, logs/  (bind-mount a large disk)
# /state : mirror.db  (named volume recommended for SQLite WAL)
VOLUME ["/data", "/state"]

HEALTHCHECK --interval=2m --timeout=15s --start-period=5m --retries=3 CMD ["python", "/app/healthcheck.py"]
STOPSIGNAL SIGTERM
ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["run"]
