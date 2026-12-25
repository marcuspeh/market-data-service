"""Readiness checks behind ``GET /health``.

The Longbridge check is fed by :class:`LongbridgeProbe`: a background job
that makes a minimal authenticated Longbridge call on an interval and
records the outcome. ``/health`` reads that stored state instead of
calling Longbridge itself, so a health poll never waits on the upstream
and never adds upstream traffic.
"""
from __future__ import annotations

import os
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from app.clients.longbridge import LongbridgeClient
from app.config.settings import NY_TZ, Settings, get_settings
from app.logging_setup import client

log = client()

#: The last probe is stale once it is this many intervals old. Allows a
#: couple of missed runs (long probe timeout, scheduler jitter) before the
#: session is reported unhealthy.
STALE_AFTER_INTERVALS = 3


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    detail: str | None = None


def check_polygon_key(settings: Settings) -> CheckResult:
    if (settings.polygon_api_key or "").strip():
        return CheckResult(True)
    return CheckResult(False, "POLYGON_API_KEY is not configured")


def check_cache_dir_writable(settings: Settings) -> CheckResult:
    """The parquet cache root must already exist and accept a write."""
    path = Path(settings.data_dir)
    if not path.is_dir():
        return CheckResult(False, f"cache directory {path} does not exist")
    try:
        fd, probe = tempfile.mkstemp(dir=path, prefix=".health-")
        try:
            os.write(fd, b"ok")
        finally:
            os.close(fd)
            os.unlink(probe)
    except OSError as e:
        return CheckResult(False, f"cache directory {path} is not writable: {e}")
    return CheckResult(True)


class LongbridgeProbe:
    """Periodic Longbridge session probe with the last outcome stored."""

    def __init__(
        self,
        settings: Settings | None = None,
        client: LongbridgeClient | None = None,
        *,
        interval_seconds: float | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._client = client or LongbridgeClient(self._settings)
        self._interval = (
            interval_seconds
            if interval_seconds is not None
            else self._settings.longbridge_probe_interval_seconds
        )
        self._scheduler = AsyncIOScheduler(timezone=str(NY_TZ))
        self._started = False
        self._last_attempt_at: float | None = None
        self._last_ok: bool | None = None
        self._last_error: str | None = None

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._scheduler.start()
        self._scheduler.add_job(
            self._probe,
            trigger=IntervalTrigger(seconds=self._interval),
            id="longbridge_health_probe",
            replace_existing=True,
            # Run once right away so /health does not wait a full interval
            # for the first result; the job runs in the background and
            # does not block startup.
            next_run_time=datetime.now(NY_TZ),
            coalesce=True,
            max_instances=1,
        )
        log.info("Longbridge health probe started (every %ss)", self._interval)

    def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        self._scheduler.shutdown(wait=False)
        log.info("Longbridge health probe stopped")

    async def aclose(self) -> None:
        """Nothing to release: the probe holds no connection pool."""

    async def _probe(self) -> None:
        self._last_attempt_at = time.monotonic()
        try:
            await self._client.probe()
        except Exception as e:  # noqa: BLE001 — a failed probe must not kill the job
            if self._last_ok is not False:
                log.warn("Longbridge health probe failed: %s", e)
            self._last_ok = False
            self._last_error = str(e)
        else:
            if self._last_ok is not True:
                log.info("Longbridge health probe healthy")
            self._last_ok = True
            self._last_error = None

    def check(self) -> CheckResult:
        if not self._client.credentials_configured:
            return CheckResult(False, "LONGBRIDGE_* credentials are not configured")
        if self._last_attempt_at is None:
            return CheckResult(False, "Longbridge probe has not completed yet")
        if not self._last_ok:
            return CheckResult(
                False,
                f"last Longbridge probe failed: {self._last_error or 'unknown error'}",
            )
        age = time.monotonic() - self._last_attempt_at
        if age > self._interval * STALE_AFTER_INTERVALS:
            return CheckResult(False, f"last Longbridge probe is stale ({age:.0f}s old)")
        return CheckResult(True)
