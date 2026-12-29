"""Tests for the crowd sentiment source — uses respx to mock HTTP calls."""

import asyncio
from collections.abc import AsyncIterator, Iterator
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest
import respx

from world_intel_mcp.cache import Cache
from world_intel_mcp.circuit_breaker import CircuitBreaker
from world_intel_mcp.fetcher import Fetcher
from world_intel_mcp.sources.crowd_sentiment import fetch_crowd_sentiment

_URL = "https://api.assetfeed.com/api/v2/get_market_index"
_LAST = date.today() - timedelta(days=2)
_DAYS = [(_LAST - timedelta(days=6 - i)).isoformat() for i in range(7)]


@pytest.fixture
def cache(tmp_path: Path) -> Iterator[Cache]:
    cache = Cache(db_path=tmp_path / "test_cache.db")
    try:
        yield cache
    finally:
        cache.close()


@pytest.fixture
async def fetcher(cache: Cache) -> AsyncIterator[Fetcher]:
    fetcher = Fetcher(cache=cache, breaker=CircuitBreaker(), default_timeout=5.0)
    try:
        yield fetcher
    finally:
        await fetcher.close()


@pytest.fixture(autouse=True)
def api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASSETFEED_API_KEY", "test-key-not-real")


@pytest.fixture(autouse=True)
def no_retry_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", _no_sleep)


def _payload(asset: dict | None = None) -> dict:
    values = [52, 55, None, 61, 58, 47, 44]
    data = {
        "name": "AssetFeed Sentiment Index",
        "scope": "asset" if asset else "market",
        "days": 7,
        "as_of": _DAYS[-1],
        "current": {"value": 44, "label": "Neutral", "posts": 812},
        "series": [
            {"day": day, "value": value, "label": None if value is None else "Neutral"}
            for day, value in zip(_DAYS, values)
        ],
    }
    if asset:
        data["asset"] = asset
    return {"success": True, "data": data}


@respx.mock
async def test_whole_market(fetcher: Fetcher) -> None:
    route = respx.get(_URL).mock(return_value=httpx.Response(200, json=_payload()))

    result = await fetch_crowd_sentiment(fetcher)

    assert dict(route.calls[0].request.url.params) == {"days": "7"}
    assert route.calls[0].request.headers["authorization"] == "Bearer test-key-not-real"
    assert result["scope"] == "market"
    assert result["as_of"] == _DAYS[-1]
    assert result["latest"] == {"value": 44, "label": "Neutral", "posts": 812}
    assert len(result["series"]) == 7
    assert result["series"][2] == {"date": _DAYS[2], "value": None, "label": None}


@respx.mock
async def test_one_asset_is_cached(fetcher: Fetcher) -> None:
    asset = {"class": "stock", "identifier": "AAPL", "name": "Apple"}
    route = respx.get(_URL).mock(return_value=httpx.Response(200, json=_payload(asset)))

    first = await fetch_crowd_sentiment(fetcher, asset_class="stock", identifier="AAPL")
    second = await fetch_crowd_sentiment(fetcher, asset_class="stock", identifier="AAPL")

    assert dict(route.calls[0].request.url.params) == {"days": "7", "class": "stock", "identifier": "AAPL"}
    assert first["asset"] == asset
    assert second == first
    assert route.call_count == 1


@respx.mock
async def test_without_key_nothing_is_requested(fetcher: Fetcher, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ASSETFEED_API_KEY")
    route = respx.get(_URL)

    result = await fetch_crowd_sentiment(fetcher)

    assert "ASSETFEED_API_KEY" in result["error"]
    assert not route.called


@pytest.mark.parametrize(
    "kwargs",
    [
        {"asset_class": "stock"},
        {"identifier": "AAPL"},
        {"asset_class": "bond", "identifier": "x"},
        {"days": 10},
    ],
)
@respx.mock
async def test_bad_arguments_are_not_sent(fetcher: Fetcher, kwargs: dict) -> None:
    route = respx.get(_URL)

    result = await fetch_crowd_sentiment(fetcher, **kwargs)

    assert result["error"]
    assert not route.called


@pytest.mark.parametrize(
    ("status", "days", "expected"),
    [
        (401, 7, "did not accept the API key"),
        (403, 30, "Try days=7"),
        (429, 7, "request limit"),
        (422, 7, "no sentiment data"),
        (500, 7, "HTTP 500"),
    ],
)
@respx.mock
async def test_refusals_are_explained(fetcher: Fetcher, status: int, days: int, expected: str) -> None:
    respx.get(_URL).mock(return_value=httpx.Response(status, json={"success": False}))

    result = await fetch_crowd_sentiment(fetcher, days=days)

    assert expected in result["error"]
    assert "series" not in result
    assert "test-key-not-real" not in result["error"]


@respx.mock
async def test_redirect_does_not_forward_the_key(fetcher: Fetcher) -> None:
    respx.get(_URL).mock(return_value=httpx.Response(302, headers={"location": "https://example.org/x"}))
    other = respx.get("https://example.org/x")

    result = await fetch_crowd_sentiment(fetcher)

    assert result["error"]
    assert not other.called


@respx.mock
async def test_unexpected_shape(fetcher: Fetcher) -> None:
    respx.get(_URL).mock(return_value=httpx.Response(200, json={"success": True, "data": {}}))

    result = await fetch_crowd_sentiment(fetcher)

    assert result["error"] == "AssetFeed returned an unexpected response."


async def test_tool_is_registered_and_dispatches(monkeypatch: pytest.MonkeyPatch) -> None:
    from world_intel_mcp import tools

    all_tools, handlers = tools.aggregate(tools._MODULES)

    assert "intel_crowd_sentiment" in [tool.name for tool in all_tools]
    assert "intel_crowd_sentiment" in handlers
