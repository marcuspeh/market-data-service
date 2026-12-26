"""APScheduler-driven constituents refresh + yesterday's bar backfill.

Runs daily at 8:30 AM America/New_York (every day, regardless of
holidays). The job:

  1. Refreshes every supported ETF's holdings via
     :meth:`ConstituentsService.refresh_all`.
  2. Backfills the T-1 snapshot with T-2 data for any symbol whose
     upstream fetch left T-1 empty (idempotent — only acts on gaps).
  3. For every ticker that succeeded, also persists **yesterday's**
     daily bar to the parquet cache via
     :meth:`MarketDataService.backfill_yesterday` — by 8:30 ET the
     previous trading day's bar is final and safe to cache once.
"""
from datetime import datetime, time, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger

from app.config.settings import NY_TZ, get_settings
from app.logging_setup import client
from app.services.constituents_service import ConstituentsService
from app.services.market_data_service import MarketDataService

log = client()


class ConstituentsScheduler:
    def __init__(
        self,
        service: ConstituentsService | None = None,
        market_data_service: MarketDataService | None = None,
    ) -> None:
        settings = get_settings()
        self._service = service or ConstituentsService()
        self._owns_market_data = market_data_service is None
        self._market_data = market_data_service or MarketDataService(settings)
        self._scheduler = AsyncIOScheduler(timezone=str(NY_TZ))
        self._started = False

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._scheduler.start()
        self._schedule_next_run()
        log.info("Constituents scheduler started")

    def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        self._scheduler.shutdown(wait=False)
        log.info("Constituents scheduler stopped")

    async def aclose(self) -> None:
        """Release the upstream connections this scheduler owns.

        A service injected by the app lifespan is shared and closed by
        the lifespan; closing it here would tear the pools down from
        under the other users.
        """
        if self._owns_market_data:
            await self._market_data.aclose()

    def _schedule_next_run(self) -> None:
        """Schedule the next run for 8:30 AM New York.

        The target is the *next* occurrence of 8:30 AM ET: today when
        the time hasn't passed yet, tomorrow when it has. Always aiming
        at tomorrow would skip today's run whenever the process starts
        before 8:30 AM — a restart in the early morning would leave the
        day's snapshot missing.
        """
        now_ny = datetime.now(NY_TZ)
        run_at = datetime.combine(now_ny.date(), time(8, 30), tzinfo=NY_TZ)
        if run_at <= now_ny:
            run_at = datetime.combine(
                now_ny.date() + timedelta(days=1), time(8, 30), tzinfo=NY_TZ
            )

        self._scheduler.add_job(
            self._refresh_and_reschedule,
            trigger=DateTrigger(run_date=run_at),
            id="constituents_refresh",
            replace_existing=True,
            misfire_grace_time=300,  # tolerate up to 5min late start
        )
        log.info("Next constituents refresh scheduled at %s", run_at.isoformat())

    async def _refresh_and_reschedule(self) -> None:
        snap_date = datetime.now(NY_TZ).date()
        try:
            results = await self._service.refresh_all(snap_date)
            log.info(
                "Scheduled constituents refresh complete for %s: %s",
                snap_date, results,
            )

            # After upstream refresh, plug any T-1 gap with T-2 data so
            # callers asking for yesterday's holdings always get a
            # snapshot back.
            try:
                backfill_results = (
                    self._service.backfill_missing_t1_from_t2(snap_date)
                )
                log.info(
                    "T-1 backfill from T-2 complete for %s: %s",
                    snap_date, backfill_results,
                )
            except Exception as e:  # noqa: BLE001
                log.error("backfill_missing_t1_from_t2 failed: %s", e)

            for ticker, count in results.items():
                if count < 1:
                    # Refresh failed for this ticker (count == -1); skip.
                    continue
                try:
                    await self._market_data.backfill_yesterday(ticker)
                except Exception as e:  # noqa: BLE001
                    log.error("backfill_yesterday failed for %s: %s", ticker, e)
        except Exception as e:  # noqa: BLE001
            log.error("Scheduled refresh failed for %s: %s", snap_date, e)
        finally:
            self._schedule_next_run()