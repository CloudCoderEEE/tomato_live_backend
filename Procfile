web: python manage.py migrate --noinput && uvicorn config.asgi:application --host 0.0.0.0 --port ${PORT:-8000} --lifespan off
worker: celery -A config worker --loglevel=info --concurrency=8
beat: celery -A config beat --loglevel=info
