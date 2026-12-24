"""Optional AssetFeed block for the crypto Sentiment analyst (offline)."""

from __future__ import annotations

import io
import json
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from tradingagents.agents.analysts import sentiment_analyst
from tradingagents.dataflows import assetfeed
from tradingagents.dataflows.config import set_config
from tradingagents.default_config import _apply_env_overrides

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).parent / "fixtures" / "assetfeed"
KEY = "test-key-not-real"
# The fixtures hold seven days ending two days before this trade date.
TRADE_DATE = "2026-01-10"


def _fixture(name):
    return (FIXTURES / name).read_bytes()


class FakeApi:
    """Stands in for ``urlopen``; answers by endpoint and kind."""

    def __init__(self, **overrides):
        self.answers = {
            "search_cryptos": _fixture("search_btc.json"),
            "mentions": _fixture("chart_mentions_btc.json"),
            "index": _fixture("chart_index_btc.json"),
            **overrides,
        }
        self.requests = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        url = urlsplit(request.full_url)
        query = parse_qs(url.query)
        name = query["kind"][0] if "kind" in query else url.path.rsplit("/", 1)[-1]
        answer = self.answers[name]
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(answer)


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setenv("ASSETFEED_API_KEY", KEY)
    fake = FakeApi()
    with patch.object(assetfeed, "urlopen", fake):
        yield fake


def _rows(block):
    return [line for line in block.splitlines() if line.startswith("2026-")]


def test_block_lists_the_seven_days_the_api_returned(api):
    block = assetfeed.fetch_assetfeed_daily("BTC-USD", TRADE_DATE)

    assert "Bitcoin" in block
    assert _rows(block) == [
        "2026-01-02 | 110 | 41",
        "2026-01-03 | 120 | 44",
        "2026-01-04 | 130 | n/a",
        "2026-01-05 | 90 | 52",
        "2026-01-06 | 95 | 49",
        "2026-01-07 | 140 | 55",
        "2026-01-08 | 150 | n/a",
    ]
    assert "n/a means no value for that day, not zero" in block


def test_requests_ask_for_seven_days_and_send_the_key_as_a_header(api):
    assetfeed.fetch_assetfeed_daily("BTC", TRADE_DATE)

    urls = [r.full_url for r in api.requests]
    assert urls == [
        "https://api.assetfeed.com/api/v2/search_cryptos?query=BTC",
        "https://api.assetfeed.com/api/v2/get_chart_data?class=crypto&identifier=BTC&kind=mentions&days=7",
        "https://api.assetfeed.com/api/v2/get_chart_data?class=crypto&identifier=BTC&kind=index&days=7",
    ]
    for request in api.requests:
        assert request.unredirected_hdrs["X-api-token"] == KEY
        assert KEY not in request.full_url


def test_days_after_the_trade_date_are_left_out(api):
    block = assetfeed.fetch_assetfeed_daily("BTC", "2026-01-04")

    assert [row[:10] for row in _rows(block)] == ["2026-01-02", "2026-01-03", "2026-01-04"]


def test_trade_date_older_than_the_data_says_so(api):
    block = assetfeed.fetch_assetfeed_daily("BTC", "2025-11-01")

    assert block == "<no AssetFeed data for BTC on or before 2025-11-01>"


def test_missing_key_sends_no_request(monkeypatch):
    monkeypatch.delenv("ASSETFEED_API_KEY", raising=False)
    fake = FakeApi()
    with patch.object(assetfeed, "urlopen", fake):
        block = assetfeed.fetch_assetfeed_daily("BTC", TRADE_DATE)

    assert block == "<AssetFeed unavailable: ASSETFEED_API_KEY is not set>"
    assert fake.requests == []


def test_one_failing_series_keeps_the_other(api):
    api.answers["index"] = HTTPError("url", 422, "no data", {}, None)

    block = assetfeed.fetch_assetfeed_daily("BTC", TRADE_DATE)

    assert _rows(block)[0] == "2026-01-02 | 110 | n/a"
    assert len(_rows(block)) == 7


@pytest.mark.parametrize(
    "answer",
    [
        HTTPError("url", 429, "limit", {}, None),
        TimeoutError("slow"),
        b"<html>",
        json.dumps({"success": False, "error": {"code": "x"}}).encode(),
        json.dumps({"success": True, "data": []}).encode(),
    ],
)
def test_failures_become_a_placeholder_without_the_key(api, answer):
    api.answers["mentions"] = answer
    api.answers["index"] = answer

    block = assetfeed.fetch_assetfeed_daily("BTC", TRADE_DATE)

    assert block.startswith("<AssetFeed unavailable")
    assert KEY not in block


def test_unknown_symbol_requests_no_series(api):
    block = assetfeed.fetch_assetfeed_daily("HYPE", TRADE_DATE)

    assert block == "<AssetFeed has no coin with the symbol HYPE>"
    assert len(api.requests) == 1


def test_hyperliquid_thousand_unit_symbol_is_searched_as_the_coin(api):
    assetfeed.fetch_assetfeed_daily("kPEPE", TRADE_DATE)

    assert api.requests[0].full_url.endswith("search_cryptos?query=PEPE")


def _run_analyst(asset_type, fetch):
    seen = {}

    def fake_invoke(structured, llm, messages, render, name):
        seen["system"] = messages[0].content
        return "report"

    news = MagicMock()
    news.func.return_value = "news"
    with (
        patch.object(sentiment_analyst, "get_news", news),
        patch.object(sentiment_analyst, "fetch_stocktwits_messages", return_value="twits"),
        patch.object(sentiment_analyst, "fetch_reddit_posts", return_value="reddit"),
        patch.object(sentiment_analyst, "fetch_assetfeed_daily", fetch),
        patch.object(sentiment_analyst, "invoke_structured_or_freetext", fake_invoke),
    ):
        node = sentiment_analyst.create_sentiment_analyst(MagicMock())
        node(
            {
                "company_of_interest": "BTC",
                "trade_date": TRADE_DATE,
                "asset_type": asset_type,
                "messages": [],
            }
        )
    return seen["system"]


def test_analyst_leaves_assetfeed_out_by_default():
    fetch = MagicMock()

    system = _run_analyst("crypto", fetch)

    fetch.assert_not_called()
    assert "AssetFeed" not in system
    assert "three complementary data sources" in system


def test_analyst_adds_the_block_to_crypto_runs_when_enabled():
    set_config({"assetfeed_enabled": True})
    fetch = MagicMock(return_value="ASSETFEED-BLOCK")

    system = _run_analyst("crypto", fetch)

    fetch.assert_called_once_with("BTC", TRADE_DATE)
    assert "<start_of_assetfeed>\nASSETFEED-BLOCK\n<end_of_assetfeed>" in system
    assert "four complementary data sources" in system


def test_analyst_skips_assetfeed_on_stock_runs():
    set_config({"assetfeed_enabled": True})
    fetch = MagicMock()

    system = _run_analyst("stock", fetch)

    fetch.assert_not_called()
    assert "AssetFeed" not in system


def test_env_variable_turns_the_block_on(monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_ASSETFEED_ENABLED", "true")

    assert _apply_env_overrides({"assetfeed_enabled": False})["assetfeed_enabled"] is True


def _chart(*points):
    """A chart reply from ``(date, value)`` pairs of raw JSON text."""
    series = ",".join(f'{{"date": {d}, "value": {v}}}' for d, v in points)
    return f'{{"success": true, "data": {{"series": [{series}]}}}}'.encode()


@pytest.mark.parametrize(
    "value",
    ["1e400", "NaN", "Infinity", "-Infinity", "1" + "0" * 400, "-5", "true", '"many"', "[1]"],
)
def test_impossible_values_are_shown_as_missing(api, value):
    api.answers["mentions"] = _chart(('"2026-01-02"', value), ('"2026-01-03"', "7"))
    api.answers["index"] = _chart(('"2026-01-02"', value), ('"2026-01-03"', "55.5"))

    block = assetfeed.fetch_assetfeed_daily("BTC", TRADE_DATE)

    assert _rows(block) == ["2026-01-02 | n/a | n/a", "2026-01-03 | 7 | 55.5"]


def test_index_outside_its_scale_is_shown_as_missing(api):
    api.answers["mentions"] = _chart(('"2026-01-02"', "250"))
    api.answers["index"] = _chart(('"2026-01-02"', "101"))

    block = assetfeed.fetch_assetfeed_daily("BTC", TRADE_DATE)

    assert _rows(block) == ["2026-01-02 | 250 | n/a"]


@pytest.mark.parametrize("date", ["20260102", "1" + "0" * 400, '["2026-01-02"]'])
def test_point_with_a_non_text_date_is_skipped(api, date):
    api.answers["mentions"] = _chart((date, "3"), ('"2026-01-03"', "7"))
    api.answers["index"] = _chart(('"2026-01-03"', "50"))

    block = assetfeed.fetch_assetfeed_daily("BTC", TRADE_DATE)

    assert _rows(block) == ["2026-01-03 | 7 | 50"]
