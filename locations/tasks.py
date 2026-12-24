import logging

from celery import shared_task
from django.conf import settings

from core.redis_client import RedisKeys, get_redis

logger = logging.getLogger(__name__)

BATCH_SIZE = 200


@shared_task(name="locations.tasks.worker_heartbeat")
def worker_heartbeat() -> None:
    """Scheduled by Beat, run by the worker: a fresh key proves both are alive."""
    get_redis().set(
        RedisKeys.WORKER_HEARTBEAT, "1", ex=settings.WORKER_HEARTBEAT_INTERVAL_SECONDS * 4
    )


@shared_task(name="locations.tasks.cleanup_expired_riders")
def cleanup_expired_riders() -> dict[str, int]:
    """
    Periodic Celery Beat task that ZREMs riders whose 60s online TTL key
    has expired from the Redis GEO sorted set `riders:geo`.
    """
    r = get_redis()
    rider_ids = r.zrange(RedisKeys.RIDERS_GEO, 0, -1) or []
    removed = 0

    for i in range(0, len(rider_ids), BATCH_SIZE):
        batch = rider_ids[i : i + BATCH_SIZE]
        pipe = r.pipeline()
        for rid in batch:
            pipe.exists(RedisKeys.rider_online(str(rid)))
        flags = pipe.execute()
        expired = [str(rid) for rid, exists in zip(batch, flags) if not exists]
        if expired:
            removed += int(r.zrem(RedisKeys.RIDERS_GEO, *expired))

    if removed:
        logger.info("Cleaned %d expired riders from %s", removed, RedisKeys.RIDERS_GEO)
    return {"checked": len(rider_ids), "removed": removed}
