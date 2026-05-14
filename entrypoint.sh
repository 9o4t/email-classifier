#!/bin/sh
set -e

# Make /data exist even when Railway hasn't mounted the volume yet.
mkdir -p /data

# Start the poller in the background. Logs go to stdout via Python's
# stream logger, so they end up in Railway's log feed.
python -m src.poller &
POLLER_PID=$!

# When the container gets SIGTERM, forward it to the poller.
trap "kill -TERM $POLLER_PID 2>/dev/null || true" TERM INT

# Foreground: gunicorn serving the web UI. Two workers — one handles
# feedback posts, one serves the index, no need for more at this scale.
exec gunicorn \
    --chdir /app/src \
    --bind "0.0.0.0:${PORT:-8000}" \
    --workers 2 \
    --timeout 30 \
    --access-logfile - \
    web:app
