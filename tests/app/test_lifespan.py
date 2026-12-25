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
    monkeypatch.setattr(main_module, "LongbridgeProbe", lambda: probe)
    return probe


def test_a_failing_scheduler_does_not_strand_the_other_pools(
    monkeypatch: pytest.MonkeyPatch,
    healthy_health,
):
    failing = _StubScheduler(fail_on_stop=True)
    healthy = _StubScheduler()
    released: list[str] = []

    monkeypatch.setattr(main_module, "ConstituentsScheduler", lambda: failing)
    monkeypatch.setattr(main_module, "ReconcileScheduler", lambda: healthy)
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

    monkeypatch.setattr(main_module, "ConstituentsScheduler", lambda: failing)
    monkeypatch.setattr(main_module, "ReconcileScheduler", lambda: None)
    _stub_probe(monkeypatch)

    async def _fake_close() -> None:
        pass

    monkeypatch.setattr(main_module, "close_market_data_api", _fake_close)

    with TestClient(main_module.app) as client:
        assert client.get("/health").status_code == 200

    assert failing.stopped
    assert failing.closed
