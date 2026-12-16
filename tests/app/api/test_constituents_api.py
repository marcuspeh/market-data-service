"""HTTP-level tests for the GET /constituents endpoint."""
from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from app.api import constituents as constituents_api
from app.api.constituents import router
from app.services.constituents_service import ConstituentsService
from app.services.constituents_store import ConstituentsStore


@pytest.fixture
def store(tmp_path: Path) -> ConstituentsStore:
    store = ConstituentsStore(tmp_path)
    store.write_snapshot("SPY", date(2026, 7, 31), ["OLD"])
    store.write_snapshot("SPY", date(2026, 8, 10), ["NVDA", "AAPL"])
    store.write_snapshot("SPY", date(2026, 8, 12), ["NVDA", "MSFT"])
    return store


@pytest.fixture
def app(store: ConstituentsStore, monkeypatch: pytest.MonkeyPatch) -> FastAPI:
    monkeypatch.setattr(
        constituents_api, "_service", ConstituentsService(store=store)
    )
    application = FastAPI()
    application.include_router(router)
    return application


@pytest.fixture
async def client(app: FastAPI):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as http_client:
        yield http_client


async def test_single_date_response_is_unchanged(client: httpx.AsyncClient):
    response = await client.get(
        "/constituents", params={"etf": "SPY", "date": "2026-08-12"}
    )

    assert response.status_code == 200
    assert response.json() == {
        "symbol": "SPY",
        "date": "2026-08-12",
        "source": "parquet",
        "constituents": ["NVDA", "MSFT"],
    }


async def test_range_returns_stored_snapshots_and_omits_missing_dates(
    client: httpx.AsyncClient,
):
    response = await client.get(
        "/constituents",
        params={"etf": "SPY", "from": "2026-07-01", "to": "2026-08-31"},
    )

    assert response.status_code == 200
    assert response.json() == {
        "symbol": "SPY",
        "from": "2026-07-01",
        "to": "2026-08-31",
        "source": "parquet",
        "snapshots": [
            {"date": "2026-07-31", "constituents": ["OLD"]},
            {"date": "2026-08-10", "constituents": ["NVDA", "AAPL"]},
            {"date": "2026-08-12", "constituents": ["NVDA", "MSFT"]},
        ],
    }


async def test_range_to_defaults_to_today_ny(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(
        constituents_api.Settings,
        "now_ny_date",
        staticmethod(lambda: date(2026, 8, 31)),
    )

    response = await client.get(
        "/constituents", params={"etf": "SPY", "from": "2026-08-11"}
    )

    assert response.status_code == 200
    assert response.json()["to"] == "2026-08-31"
    assert response.json()["snapshots"] == [
        {"date": "2026-08-12", "constituents": ["NVDA", "MSFT"]}
    ]


async def test_single_date_with_no_snapshot_is_404(client: httpx.AsyncClient):
    response = await client.get(
        "/constituents", params={"etf": "SPY", "date": "2026-09-01"}
    )

    assert response.status_code == 404
    assert response.json() == {
        "detail": "No constituents snapshot for SPY on 2026-09-01"
    }


async def test_range_with_no_snapshots_is_404(client: httpx.AsyncClient):
    response = await client.get(
        "/constituents",
        params={"etf": "SPY", "from": "2026-09-01", "to": "2026-09-30"},
    )

    assert response.status_code == 404
    assert response.json() == {
        "detail": (
            "No constituents snapshot for SPY between 2026-09-01 and 2026-09-30"
        )
    }


async def test_unknown_symbol_with_range_is_400(client: httpx.AsyncClient):
    response = await client.get(
        "/constituents",
        params={"etf": "XLK", "from": "2026-08-01", "to": "2026-08-31"},
    )

    assert response.status_code == 400


@pytest.mark.parametrize(
    "params",
    [
        {"etf": "SPY", "date": "2026-08-12", "from": "2026-08-01"},
        {"etf": "SPY", "date": "2026-08-12", "to": "2026-08-31"},
        {"etf": "SPY", "to": "2026-08-31"},
        {"etf": "SPY", "from": "2026-08-12", "to": "2026-08-01"},
        {"etf": "SPY"},
    ],
)
async def test_invalid_param_combinations_are_400(
    client: httpx.AsyncClient, params: dict
):
    response = await client.get("/constituents", params=params)

    assert response.status_code == 400
