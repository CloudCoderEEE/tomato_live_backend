#!/usr/bin/env bash
set -eu

ROLE="${RUN_MODE:-${SERVICE_ROLE:-all}}"
PORT="${PORT:-8000}"

prepare() {
  python manage.py migrate --noinput
  python manage.py ensure_admin
  python manage.py ensure_demo_accounts
}
# No access log: tracking URLs may carry ?token=<jwt>. Keep-alive must outlast the 5s ping
# interval (Uvicorn defaults to exactly 5s), or pings race with the server closing the socket.
WEB="uvicorn config.asgi:application --host 0.0.0.0 --port $PORT --workers ${UVICORN_WORKERS:-1} --lifespan off --no-access-log --timeout-keep-alive 75"
WORKER="celery -A config worker --loglevel=info --concurrency=${CELERY_CONCURRENCY:-4}"
BEAT="celery -A config beat --loglevel=warning --schedule=/tmp/celerybeat-schedule"

case "$ROLE" in
  web) prepare; exec $WEB ;;
  worker) exec $WORKER ;;
  beat) exec $BEAT ;;
esac

# Single-container mode. If any process dies the container exits so the platform restarts it
# (a dead worker must not hide behind a healthy web server), and on SIGTERM all three get to
# shut down cleanly so Celery can hand unfinished tasks back to the queue.
prepare
$WORKER &
$BEAT &
$WEB &

stopping=0
trap 'stopping=1' TERM INT
wait -n || true
kill -TERM $(jobs -p) 2>/dev/null || true
wait || true
[ "$stopping" = 1 ] && exit 0
echo "start.sh: a process exited, stopping the container so it restarts" >&2
exit 1
