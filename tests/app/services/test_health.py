"""Readiness checks backing GET /health."""
from __future__ import annotations

from pathlib import Path

import httpx
import pytest

import app.services.health as health_module
from app import main as main_module
from app.clients.longbridge import LongbridgeClient, LongbridgeError
from app.config.settings import Settings
from app.services.health import (
    CheckResult,
    LongbridgeProbe,
    check_cache_dir_writable,
    check_polygon_key,
)
from tests.conftest import FakeSettings


class TestPolygonKeyCheck:
    def test_configured_key_passes(self):
        settings = FakeSettings(polygon_api_key="secret")
        assert check_polygon_key(settings) == CheckResult(True)

    @pytest.mark.parametrize("key", ["", "   "])
    def test_missing_or_blank_key_fails(self, key: str):
        result = check_polygon_key(FakeSettings(polygon_api_key=key))
        assert result.ok is False
        assert "POLYGON_API_KEY" in result.detail


class TestCacheDirCheck:
    def test_existing_writable_dir_passes(self, tmp_path: Path):
        settings = FakeSettings(data_dir=str(tmp_path))
        assert check_cache_dir_writable(settings) == CheckResult(True)

    def test_missing_dir_fails(self, tmp_path: Path):
        settings = FakeSettings(data_dir=str(tmp_path / "missing"))
        result = check_cache_dir_writable(settings)
        assert result.ok is False
        assert "does not exist" in result.detail

    def test_read_only_dir_fails(self, tmp_path: Path):
        readonly = tmp_path / "readonly"
        readonly.mkdir()
        readonly.chmod(0o555)
        try:
            result = check_cache_dir_writable(FakeSettings(data_dir=str(readonly)))
        finally:
            readonly.chmod(0o755)
        assert result.ok is False
        assert "not writable" in result.detail


class TestLongbridgeProbe:
    def _probe(self, settings: FakeSettings | None = None, **kwargs):
        settings = settings or FakeSettings()
        client = kwargs.pop("client", None) or LongbridgeClient(settings)
        return LongbridgeProbe(settings, client, interval_seconds=60.0), client

    def test_unprobed_is_unhealthy(self):
        probe, _ = self._probe()
        result = probe.check()
        assert result.ok is False
        assert "not completed" in result.detail

    def test_missing_credentials_is_unhealthy(self):
        settings = Settings(_env_file=None)
        probe, _ = self._probe(settings)
        result = probe.check()
        assert result.ok is False
        assert "credentials" in result.detail

    async def test_successful_probe_marks_healthy(self):
        probe, client = self._probe()

        async def fake_probe() -> None:
            return None

        client.probe = fake_probe  # type: ignore[method-assign]
        await probe._probe()

        assert probe.check() == CheckResult(True)

    async def test_failed_probe_is_unhealthy(self):
        probe, client = self._probe()

        async def failing_probe() -> None:
            raise LongbridgeError("upstream down")

        client.probe = failing_probe  # type: ignore[method-assign]
        await probe._probe()

        result = probe.check()
        assert result.ok is False
        assert "upstream down" in result.detail

    async def test_recovery_after_failure_is_healthy(self):
        probe, client = self._probe()
        state = {"fail": True}

        async def fake_probe() -> None:
            if state["fail"]:
                raise LongbridgeError("boom")

        client.probe = fake_probe  # type: ignore[method-assign]

        await probe._probe()
        assert probe.check().ok is False

        state["fail"] = False
        await probe._probe()
        assert probe.check() == CheckResult(True)

    async def test_stale_probe_is_unhealthy(self, monkeypatch: pytest.MonkeyPatch):
        probe, client = self._probe()

        async def fake_probe() -> None:
            return None

        client.probe = fake_probe  # type: ignore[method-assign]

        now = [1000.0]
        monkeypatch.setattr(health_module.time, "monotonic", lambda: now[0])
        await probe._probe()
        assert probe.check().ok is True

        now[0] += 60.0 * 3 + 1
        result = probe.check()
        assert result.ok is False
        assert "stale" in result.detail


async def _get_health(
    monkeypatch: pytest.MonkeyPatch,
    settings: FakeSettings,
    probe: object,
) -> httpx.Response:
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)
    monkeypatch.setattr(
        main_module.app.state, "longbridge_probe", probe, raising=False
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main_module.app),
        base_url="http://test",
    ) as client:
        return await client.get("/health")


class _Probe:
    def __init__(self, result: CheckResult) -> None:
        self.result = result

    def check(self) -> CheckResult:
        return self.result


class TestHealthEndpoint:
    async def test_all_checks_healthy_returns_200(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        settings = FakeSettings(data_dir=str(tmp_path))
        response = await _get_health(monkeypatch, settings, _Probe(CheckResult(True)))

        assert response.status_code == 200
        assert response.json() == {
            "status": "ok",
            "checks": {
                "polygon_api_key": {"ok": True},
                "cache_dir": {"ok": True},
                "longbridge": {"ok": True},
            },
        }

    async def test_missing_polygon_key_returns_503(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        settings = FakeSettings(polygon_api_key="", data_dir=str(tmp_path))
        response = await _get_health(monkeypatch, settings, _Probe(CheckResult(True)))

        assert response.status_code == 503
        body = response.json()
        assert body["status"] == "unhealthy"
        assert body["checks"]["polygon_api_key"]["ok"] is False
        assert body["checks"]["longbridge"]["ok"] is True

    async def test_missing_cache_dir_returns_503(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        settings = FakeSettings(data_dir=str(tmp_path / "missing"))
        response = await _get_health(monkeypatch, settings, _Probe(CheckResult(True)))

        assert response.status_code == 503
        body = response.json()
        assert body["checks"]["cache_dir"]["ok"] is False
        assert body["checks"]["cache_dir"]["detail"]

    async def test_unhealthy_longbridge_returns_503(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        settings = FakeSettings(data_dir=str(tmp_path))
        probe = _Probe(CheckResult(False, "last Longbridge probe failed: boom"))
        response = await _get_health(monkeypatch, settings, probe)

        assert response.status_code == 503
        body = response.json()
        assert body["checks"]["longbridge"] == {
            "ok": False,
            "detail": "last Longbridge probe failed: boom",
        }

    async def test_missing_probe_returns_503(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ):
        settings = FakeSettings(data_dir=str(tmp_path))
        monkeypatch.setattr(main_module, "get_settings", lambda: settings)
        monkeypatch.delattr(
            main_module.app.state, "longbridge_probe", raising=False
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main_module.app),
            base_url="http://test",
        ) as client:
            response = await client.get("/health")

        assert response.status_code == 503
        assert response.json()["checks"]["longbridge"]["ok"] is False
