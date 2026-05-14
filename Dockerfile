FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Install deps first so the layer caches across code changes.
COPY requirements.txt /app/
RUN pip install -r requirements.txt

COPY src/ /app/src/

# Persistent volume for SQLite + per-mailbox hierarchy edits. Railway
# mounts a volume here when configured; locally docker creates it.
ENV FEEDBACK_DB_PATH=/data/email-classifier.db \
    PORT=8000

# Two processes: the poller daemon (background, no port) and the Flask
# web UI (foreground, bound to $PORT). entrypoint.sh starts the poller
# in the background, then execs gunicorn so signals propagate cleanly.
COPY entrypoint.sh /app/
RUN chmod +x /app/entrypoint.sh

EXPOSE 8000
CMD ["/app/entrypoint.sh"]
