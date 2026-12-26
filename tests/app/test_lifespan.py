"""The app's shutdown must release every connection pool.

One failing cleanup — a scheduler that was never started, say — must not
strand the pools belonging to the others: the whole point of the
shutdown block is to close them.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import main as main_module


class _StubScheduler:
    """Stands in for a scheduler, optionally failing on ``stop``."""

    def __init__(self, *, fail_on_stop: bool = False) -> None:
        self.fail_on_stop = fail_on_stop
        self.stopped = False
        self.closed = False

    def start(self) -> None:
        pass

    def stop(self) -> None:
        self.stopped = True
        if self.fail_on_stop:
            raise RuntimeError("SchedulerNotRunningError")

    async def aclose(self) -> None:
        self.closed = True


class _StubProbe(_StubScheduler):
    def check(self):
        from app.services.health import CheckResult

        return CheckResult(True)


def _stub_probe(monkeypatch: pytest.MonkeyPatch) -> _StubProbe:
    """Replace the Longbridge probe so tests never hit the network."""
    probe = _StubProbe()
    monkeypatch.setattr(
        main_module, "LongbridgeProbe", lambda *args, **kwargs: probe
    )
    return probe


def test_lifespan_shares_one_set_of_upstream_services(
    monkeypatch: pytest.MonkeyPatch,
    healthy_health,
):
    """One Polygon client, one Longbridge client and one MarketDataService.

    The API, the intraday service, both schedulers and the health probe
    must all use the same instances, so there is a single connection pool
    and a single set of TTL caches per upstream.
    """
    captured: dict[str, object] = {}

    class StubPolygon:
        def __init__(self, settings) -> None:
            self.closed = False

        async def aclose(self) -> None:
            self.closed = True

    class StubLongbridge(StubPolygon):
        pass

    monkeypatch.setattr(main_module, "PolygonClient", StubPolygon)
    monkeypatch.setattr(main_module, "LongbridgeClient", StubLongbridge)

    def constituents_factory(market_data_service=None):
        captured["constituents"] = market_data_service
        return _StubScheduler()

    def reconcile_factory(market_data_service=None):
        captured["reconcile"] = market_data_service
        return _StubScheduler()

    def probe_factory(settings, client):
        captured["probe"] = client
        return _StubProbe()

    monkeypatch.setattr(
        main_module, "ConstituentsScheduler", constituents_factory
    )
    monkeypatch.setattr(main_module, "ReconcileScheduler", reconcile_factory)
    monkeypatch.setattr(main_module, "LongbridgeProbe", probe_factory)

    with TestClient(main_module.app) as client:
        assert client.get("/health").status_code == 200
        state = main_module.app.state
        assert captured["constituents"] is state.market_data_service
        assert captured["reconcile"] is state.market_data_service
        assert captured["probe"] is state.longbridge_client
        assert state.intraday_bars_service._daily is state.market_data_service
        assert state.market_data_service._polygon is state.polygon_client
        assert state.intraday_bars_service._polygon is state.polygon_client
        assert state.market_data_service._longbridge is state.longbridge_client
        assert state.intraday_bars_service._longbridge is state.longbridge_client

    assert state.polygon_client.closed
    assert state.longbridge_client.closed


def test_a_failing_scheduler_does_not_strand_the_other_pools(
    monkeypatch: pytest.MonkeyPatch,
    healthy_health,
):
    failing = _StubScheduler(fail_on_stop=True)
    healthy = _StubScheduler()
    released: list[str] = []

    monkeypatch.setattr(
        main_module, "ConstituentsScheduler", lambda *args, **kwargs: failing
    )
    monkeypatch.setattr(
        main_module, "ReconcileScheduler", lambda *args, **kwargs: healthy
    )
    probe = _stub_probe(monkeypatch)

    async def _fake_close() -> None:
        released.append("api")

    monkeypatch.setattr(main_module, "close_market_data_api", _fake_close)

    with TestClient(main_module.app) as client:
        assert client.get("/health").status_code == 200

    # The failing scheduler was stopped (and raised), but everything
    # after it was still released.
    assert failing.stopped
    assert healthy.stopped
    assert healthy.closed
    assert probe.stopped
    assert probe.closed
    assert released == ["api"]


def test_a_scheduler_that_fails_to_stop_still_releases_its_pool(
    monkeypatch: pytest.MonkeyPatch,
    healthy_health,
):
    """``stop()`` and ``aclose()`` are guarded separately.

    A scheduler that cannot be stopped must still have the service it
    owns release its HTTP connections.
    """
    failing = _StubScheduler(fail_on_stop=True)

    monkeypatch.setattr(
        main_module, "ConstituentsScheduler", lambda *args, **kwargs: failing
    )
    monkeypatch.setattr(
        main_module, "ReconcileScheduler", lambda *args, **kwargs: None
    )
    _stub_probe(monkeypatch)

    async def _fake_close() -> None:
        pass

    monkeypatch.setattr(main_module, "close_market_data_api", _fake_close)

    with TestClient(main_module.app) as client:
        assert client.get("/health").status_code == 200

    assert failing.stopped
    assert failing.closed
