from celery import shared_task

from dispatch.services import run_dispatch_order, run_dispatch_sweep, run_offer_timeout


@shared_task(name="dispatch.tasks.dispatch_order", bind=True, max_retries=3)
def dispatch_order(
    self,
    order_id: str,
    attempt: int = 1,
    excluded_rider_ids: list[str] | None = None,
):
    return run_dispatch_order(
        order_id=order_id,
        attempt=attempt,
        excluded_rider_ids=excluded_rider_ids,
    )


@shared_task(name="dispatch.tasks.handle_offer_timeout", bind=True, max_retries=2)
def handle_offer_timeout(self, offer_id: str):
    return run_offer_timeout(offer_id=offer_id)


@shared_task(name="dispatch.tasks.sweep_dispatch")
def sweep_dispatch():
    return run_dispatch_sweep()
