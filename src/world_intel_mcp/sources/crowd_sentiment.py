"""Crowd sentiment from the AssetFeed API.

A daily sentiment index (0 = very bearish, 100 = very bullish) built from
public posts, for the whole market or one asset. It is not a price and not a
trading signal. Needs ``ASSETFEED_API_KEY``; without it nothing is requested.

API reference: https://assetfeed.com/market-data/api?utm_source=github&utm_medium=pr&utm_campaign=integrations&utm_content=world-intel-mcp
"""

import json
import logging
import os
from datetime import datetime, timezone
from urllib.parse import urlencode

from ..fetcher import Fetcher

logger = logging.getLogger("world-intel-mcp.sources.crowd_sentiment")

_URL = "https://api.assetfeed.com/api/v2/get_market_index"
_SOURCE = "assetfeed"
_CACHE_TTL = 3600  # the index changes once a day
_MAX_BYTES = 1_000_000

ASSET_CLASSES = ("crypto", "stock", "etf", "forex", "commodity")
ALLOWED_DAYS = (3, 7, 14, 30, 90, 180, 365)
DEFAULT_DAYS = 7


def _failure(message: str) -> dict:
    return {"error": message, "source": "AssetFeed"}


def _explain(status: int | None, days: int) -> str:
    if status in (401, 403) and days > DEFAULT_DAYS:
        return f"AssetFeed refused {days} days (HTTP {status}). Try days={DEFAULT_DAYS}, or check ASSETFEED_API_KEY."
    if status in (401, 403):
        return f"AssetFeed did not accept the API key (HTTP {status}). Check ASSETFEED_API_KEY."
    if status in (402, 429):
        return f"The AssetFeed request limit for this key is reached (HTTP {status}). Try again later."
    if status == 422:
        return "AssetFeed has no sentiment data for this asset. Check asset_class and identifier."
    if status is None:
        return "AssetFeed could not be reached. Try again in a few minutes."
    return f"AssetFeed request failed (HTTP {status})."


async def fetch_crowd_sentiment(
    fetcher: Fetcher,
    asset_class: str | None = None,
    identifier: str | None = None,
    days: int = DEFAULT_DAYS,
) -> dict:
    """Daily sentiment index for the whole market, or for one asset.

    Args:
        fetcher: Shared HTTP fetcher with caching and circuit breaking.
        asset_class: One of ``ASSET_CLASSES``; give it together with identifier.
        identifier: Ticker (``AAPL``), coin (``bitcoin``) or pair (``EUR-USD``).
        days: Length of the series, one of ``ALLOWED_DAYS``.

    Returns:
        Dict with scope, as_of, latest and series, or with an ``error`` string.
    """
    key = os.environ.get("ASSETFEED_API_KEY", "").strip()
    if not key:
        return _failure("Crowd sentiment is not set up. Set ASSETFEED_API_KEY to use this tool.")
    if bool(asset_class) != bool(identifier):
        return _failure("Give both asset_class and identifier for one asset, or neither for the whole market.")
    if asset_class and asset_class not in ASSET_CLASSES:
        return _failure(f"asset_class must be one of: {', '.join(ASSET_CLASSES)}.")
    if days not in ALLOWED_DAYS:
        return _failure(f"days must be one of: {', '.join(map(str, ALLOWED_DAYS))}.")

    params: dict[str, str | int] = {"days": days}
    if asset_class:
        params.update({"class": asset_class, "identifier": identifier})
    url = f"{_URL}?{urlencode(params)}"

    cache_key = f"crowd_sentiment:{asset_class}:{identifier}:{days}"
    cached = fetcher.cache.get(cache_key)
    if cached is not None:
        return cached

    # get_bytes rather than get_json: the status code tells a rejected key from
    # a reached limit. Redirects are off so the key is only sent to this host.
    response = await fetcher.get_bytes(
        url,
        source=_SOURCE,
        headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
        max_bytes=_MAX_BYTES,
        follow_redirects=False,
    )
    if not response.ok:
        return _failure(_explain(response.status, days))

    try:
        data = json.loads(response.content)["data"]
        series = [
            {"date": point["day"], "value": point["value"], "label": point["label"]}
            for point in data["series"]
        ]
        result = {
            "source": "AssetFeed",
            "scope": data["scope"],
            "asset": data.get("asset"),
            "days": data["days"],
            "as_of": data["as_of"],
            "latest": {
                "value": data["current"]["value"],
                "label": data["current"]["label"],
                "posts": data["current"]["posts"],
            },
            "series": series,
            "note": (
                "Sentiment of public posts, 0 = very bearish, 100 = very bullish. "
                "A null value is a day with too few posts, not zero. The newest day "
                "can be a couple of days old. Not a price or a trading signal."
            ),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
    except (ValueError, KeyError, TypeError):
        logger.warning("Unexpected AssetFeed response shape")
        return _failure("AssetFeed returned an unexpected response.")

    fetcher.cache.set(cache_key, result, _CACHE_TTL)
    return result
