#!/usr/bin/env sh
set -eu

ROLE="${RUN_MODE:-${SERVICE_ROLE:-all}}"
PORT="${PORT:-8000}"

if [ "$ROLE" = "web" ]; then
  python manage.py migrate --noinput
  exec uvicorn config.asgi:application --host 0.0.0.0 --port "$PORT" --workers "${UVICORN_WORKERS:-1}" --lifespan off
elif [ "$ROLE" = "worker" ]; then
  exec celery -A config worker --loglevel=info --concurrency="${CELERY_CONCURRENCY:-4}"
elif [ "$ROLE" = "beat" ]; then
  exec celery -A config beat --loglevel=info
else
  # Single-container mode: run migrations, start Celery worker + beat, then exec Uvicorn
  python manage.py migrate --noinput
  celery -A config worker --loglevel=info --concurrency="${CELERY_CONCURRENCY:-4}" &
  celery -A config beat --loglevel=info &
  exec uvicorn config.asgi:application --host 0.0.0.0 --port "$PORT" --lifespan off
fi
