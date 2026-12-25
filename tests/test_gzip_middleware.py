"""The app negotiates gzip for large responses and leaves small ones alone."""
from __future__ import annotations

import httpx

from app import main as main_module


async def test_large_response_is_gzipped_when_accepted():
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main_module.app),
        base_url="http://test",
        headers={"Accept-Encoding": "gzip"},
    ) as client:
        response = await client.get("/openapi.json")

    assert response.status_code == 200
    assert response.headers["content-encoding"] == "gzip"
    assert response.json()["info"]["title"] == "Market Data Service"


async def test_small_response_is_not_gzipped(healthy_health):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main_module.app),
        base_url="http://test",
        headers={"Accept-Encoding": "gzip"},
    ) as client:
        response = await client.get("/health")

    assert response.status_code == 200
    assert "content-encoding" not in response.headers


async def test_response_is_uncompressed_without_gzip_accept():
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main_module.app),
        base_url="http://test",
        headers={"Accept-Encoding": "identity"},
    ) as client:
        response = await client.get("/openapi.json")

    assert response.status_code == 200
    assert "content-encoding" not in response.headers
