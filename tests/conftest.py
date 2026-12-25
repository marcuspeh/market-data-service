"""Shared fixtures and helpers for the unit-test suite."""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path

import pytest

import app.config.settings as settings_module
from app import logging_setup as logging_pkg


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Wipe env vars so settings is hermetic; tests set values explicitly.

    Also force ``LOG_DISABLED=1`` so :func:`app.logging_setup.setup_logging`
    installs only the stderr handler and skips the Kafka client (mirrors
    config_store/backend's test layout).
    """
    for key in list(os.environ):
        if key.startswith(
            ("POLYGON_", "LONGBRIDGE_", "APP_", "DATA_", "LOG_", "MARKET_CALENDAR_")
        ):
            monkeypatch.delenv(key, raising=False)

    hermetic_settings = settings_module.Settings(_env_file=None)
    hermetic_settings.log_disabled = True
    settings_module.get_settings.cache_clear()

    def _get_hermetic():
        return hermetic_settings

    for module_name in (
        "app.config.settings",
        "app.main",
        "app.services.constituents_scheduler",
        "app.services.constituents_service",
        "app.services.market_data_service",
        "app.services.market_calendar",
        "app.api.market_calendar",
    ):
        try:
            monkeypatch.setattr(
                f"{module_name}.get_settings", _get_hermetic, raising=False
            )
        except AttributeError:
            pass

    # Reset the cached SDK client + root handlers so setup_logging can be
    # called freely from individual test files without leaking state.
    logging_pkg._client_instance = None
    root_handlers = list(__import__("logging").getLogger().handlers)
    for h in root_handlers:
        __import__("logging").getLogger().removeHandler(h)


@dataclass
class FakeSettings:
    """Lightweight stand-in for Settings — only the attributes our code touches."""

    polygon_api_key: str = "test-key"
    polygon_base_url: str = "https://api.polygon.io"
    max_concurrent_fetches: int = 32
    app_port: int = 3556
    market_calendar_name: str = "XNYS"
    intraday_max_bars: int = 50_000
    longbridge_app_key: str = "test-app-key"
    longbridge_app_secret: str = "test-app-secret"
    longbridge_access_token: str = "test-access-token"
    longbridge_timeout_seconds: float = 5.0
    longbridge_probe_interval_seconds: float = 60.0
    longbridge_region_suffix: str = ".US"
    longbridge_region: str = "us"
    data_dir: str = "./data"

    @property
    def market_data_dir(self) -> Path:
        return Path(self.data_dir) / "market"

    @property
    def corporate_actions_dir(self) -> Path:
        return Path(self.data_dir) / "corporate_actions"

    @property
    def market_intraday_dir(self) -> Path:
        return Path(self.data_dir) / "market_intraday"


@pytest.fixture
def fake_settings() -> FakeSettings:
    return FakeSettings()


@pytest.fixture
def healthy_health(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeSettings:
    """Make ``GET /health`` return 200: key set, writable dir, healthy probe."""
    from app import main as main_module
    from app.services.health import CheckResult

    settings = FakeSettings(polygon_api_key="test-key", data_dir=str(tmp_path))
    monkeypatch.setattr(main_module, "get_settings", lambda: settings)

    class _HealthyProbe:
        def check(self) -> CheckResult:
            return CheckResult(True)

    monkeypatch.setattr(
        main_module.app.state, "longbridge_probe", _HealthyProbe(), raising=False
    )
    return settings