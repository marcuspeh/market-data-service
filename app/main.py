from contextlib import asynccontextmanager

from fastapi import FastAPI
from starlette.middleware.gzip import GZipMiddleware

from app.api.constituents import router as constituents_router
from app.api.market_calendar import router as market_calendar_router
from app.api.market_data import aclose as close_market_data_api
from app.api.market_data import router as market_data_router
from app.logging_setup import client, setup_logging, shutdown_logging
from app.middleware.access_log import AccessLogMiddleware
from app.middleware.correlation import CorrelationIdMiddleware
from app.services.constituents_scheduler import ConstituentsScheduler
from app.services.reconcile_scheduler import ReconcileScheduler

setup_logging()
log = client()


@asynccontextmanager
async def lifespan(app: FastAPI):
    scheduler: ConstituentsScheduler | None = None
    reconcile_scheduler: ReconcileScheduler | None = None
    try:
        scheduler = ConstituentsScheduler()
        scheduler.start()
        log.info("Constituents scheduler started")
    except Exception as e:  # noqa: BLE001 — defensive top-level
        log.error("Failed to start constituents scheduler: %s", e)

    try:
        reconcile_scheduler = ReconcileScheduler()
        reconcile_scheduler.start()
        log.info("Reconciliation scheduler started")
    except Exception as e:  # noqa: BLE001 — defensive top-level
        log.error("Failed to start reconciliation scheduler: %s", e)

    try:
        yield
    finally:
        await _release(scheduler, reconcile_scheduler)
        shutdown_logging()


async def _release(
    scheduler: ConstituentsScheduler | None,
    reconcile_scheduler: ReconcileScheduler | None,
) -> None:
    """Stop the schedulers and release the upstream HTTP connections.

    Each step is guarded independently: one failure — a scheduler that
    never started, say — must not strand the other connection pools.
    """
    steps = (
        ("constituents scheduler", lambda: _close_scheduler(scheduler)),
        ("reconciliation scheduler", lambda: _close_scheduler(reconcile_scheduler)),
        ("market data API", close_market_data_api),
    )
    for label, step in steps:
        try:
            await step()
        except Exception as e:  # noqa: BLE001 — shutdown must not raise
            log.error("Releasing the %s failed: %s", label, e)


async def _close_scheduler(scheduler) -> None:
    """Stop one scheduler and release the service it owns.

    The two are guarded separately: a scheduler that fails to stop must
    still have its service's connections released.
    """
    if scheduler is None:
        return
    try:
        scheduler.stop()
    except Exception as e:  # noqa: BLE001 — shutdown must not raise
        log.error("Stopping the scheduler failed: %s", e)
    await scheduler.aclose()


app = FastAPI(title="Market Data Service", lifespan=lifespan)
# GZip sits innermost so it still sees the route's Content-Length and can
# honor its minimum_size threshold (the BaseHTTPMiddleware layers above
# turn the response into a stream without one).
app.add_middleware(GZipMiddleware)
# Correlation id wraps the access-log middleware so the generated id is
# already bound when the request/response logs fire.
app.add_middleware(AccessLogMiddleware)
app.add_middleware(CorrelationIdMiddleware)
app.include_router(constituents_router)
app.include_router(market_data_router)
app.include_router(market_calendar_router)


@app.get("/health")
async def health():
    return {"status": "ok"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8001)