"""Optional AssetFeed daily mentions and sentiment index for one coin.

AssetFeed (https://assetfeed.com/market-data/api?utm_source=github&utm_medium=pr&utm_campaign=integrations&utm_content=circuit-framework) counts the posts that mention
an asset each UTC day and derives a 0-100 sentiment index from them. Needs
``ASSETFEED_API_KEY``. Like the other sentiment sources, the fetcher always
returns a string and never raises on a failed request.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from tradingagents.crypto.instruments import parse_crypto_instrument

logger = logging.getLogger(__name__)

_API = "https://api.assetfeed.com/api/v2/{name}?{query}"
_DAYS = 7
# Hyperliquid quotes some coins per thousand units under a "k" prefix.
_THOUSAND_UNIT_BASES = {"KPEPE": "PEPE"}
# Highest believable value per chart kind; anything outside 0..limit is dropped.
_LIMITS = {"mentions": 10**9, "index": 100}
_FETCH_ERRORS = (OSError, http.client.HTTPException, ValueError)


def _get(name: str, params: dict, key: str, timeout: float):
    """Return the ``data`` member of a successful reply, else raise."""
    request = Request(
        _API.format(name=name, query=urlencode(params)),
        headers={"Accept": "application/json"},
    )
    # Unredirected, so the key is never forwarded to another host.
    request.add_unredirected_header("X-Api-Token", key)
    with urlopen(request, timeout=timeout) as response:
        reply = json.loads(response.read())
    if not isinstance(reply, dict) or reply.get("success") is not True:
        raise ValueError("unsuccessful reply")
    return reply.get("data")


def _find_coin(symbol: str, key: str, timeout: float) -> dict | None:
    """First search hit (best rank) whose symbol matches exactly."""
    coins = _get("search_cryptos", {"query": symbol}, key, timeout)
    if not isinstance(coins, list):
        raise ValueError("unexpected search reply")
    for coin in coins:
        if isinstance(coin, dict) and str(coin.get("symbol", "")).upper() == symbol:
            return coin
    return None


def _series(symbol: str, kind: str, key: str, timeout: float) -> dict:
    """``{date: value}`` for one chart kind; a value may be None."""
    data = _get(
        "get_chart_data",
        {"class": "crypto", "identifier": symbol, "kind": kind, "days": _DAYS},
        key,
        timeout,
    )
    points = data.get("series") if isinstance(data, dict) else None
    if not isinstance(points, list):
        raise ValueError("unexpected chart reply")
    return {
        p["date"]: _number(p.get("value"), _LIMITS[kind])
        for p in points
        if isinstance(p, dict) and isinstance(p.get("date"), str) and p["date"]
    }


def _number(value, limit: int):
    """``value`` if it is a number from 0 to ``limit``, else None (NaN fails too)."""
    return value if type(value) in (int, float) and 0 <= value <= limit else None


def _cell(value) -> str:
    return "n/a" if value is None else str(value)


def fetch_assetfeed_daily(ticker: str, end_date: str, timeout: float = 10.0) -> str:
    """Format the latest daily values up to ``end_date`` as a prompt block."""
    key = os.environ.get("ASSETFEED_API_KEY", "").strip()
    if not key:
        return "<AssetFeed unavailable: ASSETFEED_API_KEY is not set>"

    try:
        base = parse_crypto_instrument(ticker).base_asset
        base = _THOUSAND_UNIT_BASES.get(base, base)
        coin = _find_coin(base, key, timeout)
    except _FETCH_ERRORS as exc:
        logger.warning("AssetFeed coin lookup failed for %s: %s", ticker, exc)
        return f"<AssetFeed unavailable: {type(exc).__name__}>"
    if coin is None:
        return f"<AssetFeed has no coin with the symbol {base}>"

    series, errors = {}, []
    for kind in ("mentions", "index"):
        try:
            series[kind] = _series(coin["symbol"], kind, key, timeout)
        except _FETCH_ERRORS as exc:
            logger.warning("AssetFeed %s fetch failed for %s: %s", kind, ticker, exc)
            errors.append(type(exc).__name__)
    if not series:
        return f"<AssetFeed unavailable: {errors[0]}>"

    mentions = series.get("mentions", {})
    index = series.get("index", {})
    # Nothing later than the trade date, so a back-dated run cannot see ahead.
    dates = sorted(d for d in mentions.keys() | index.keys() if d <= end_date)
    if not dates:
        return f"<no AssetFeed data for {base} on or before {end_date}>"

    lines = [
        f"AssetFeed daily values for {coin.get('name', base)} ({base}), UTC days. "
        "Updated once a day, so the newest days may not be there yet.",
        "date | mentions | sentiment index (0 = very bearish, 100 = very bullish)",
        *(f"{d} | {_cell(mentions.get(d))} | {_cell(index.get(d))}" for d in dates),
        "n/a means no value for that day, not zero.",
    ]
    return "\n".join(lines)
