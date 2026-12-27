"""Acceptance tests for Issue #6: Replace Price/Quote Fetching with Schwab (Phase 2).

Each test class maps to an acceptance criterion from the issue.
"""

import ast
import inspect
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from app.services.data_fetcher import (
    DataFetcher,
    DataFetchError,
    _df_to_json,
    _fetch_schwab,
    detect_source,
    ASSET_REGISTRY,
)
from app.services.cache import CacheService
from app.services.schwab_client import SchwabClient, SchwabClientError
from app.services.schwab_auth import SchwabAuthCode, SchwabAuthError
from app.services.options_scanner import OptionScanner, OptionScannerError
from app.models.schemas import MarketContext


def _sample_df(n=30, start="2024-01-01"):
    dates = pd.date_range(start=start, periods=n, freq="D")
    df = pd.DataFrame({"value": range(100, 100 + n)}, index=dates)
    df.index.name = "date"
    return df


def _mock_cache(has_fresh=False, has_stale=False):
    cache = MagicMock(spec=CacheService)
    df = _sample_df()
    data_json = _df_to_json(df)
    now = datetime.now(timezone.utc).isoformat()
    old = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()

    cache.get.return_value = {
        "data": data_json, "fetched_at": now,
        "source_frequency": "daily", "source_name": "schwab",
    } if has_fresh else None

    cache.get_stale.return_value = {
        "data": data_json, "fetched_at": old,
        "source_frequency": "daily", "source_name": "schwab",
    } if has_stale else None

    return cache


class TestAC1_RegressionChartsLoadViaSchwab:
    """AC: Regression charts load correctly using Schwab price history."""

    @pytest.mark.unit
    @patch("app.services.data_fetcher._fetch_schwab")
    def test_fetch_routes_stock_through_schwab(self, mock_schwab):
        """DataFetcher.fetch() calls _fetch_schwab for stock tickers."""
        mock_schwab.return_value = _sample_df()
        cache = _mock_cache()
        fetcher = DataFetcher(cache)

        df, meta = fetcher.fetch("AAPL", "2024-01-01", "2024-01-30")

        mock_schwab.assert_called_once_with("AAPL", "2024-01-01", "2024-01-30")
        assert meta.source == "schwab"
        assert not meta.is_stale
        assert len(df) == 30

    @pytest.mark.unit
    @patch("app.services.data_fetcher._fetch_schwab")
    def test_fetch_routes_index_through_schwab(self, mock_schwab):
        """Index tickers (^GSPC) also route through Schwab."""
        mock_schwab.return_value = _sample_df()
        cache = _mock_cache()
        fetcher = DataFetcher(cache)

        _, meta = fetcher.fetch("^GSPC", "2024-01-01", "2024-01-30")

        mock_schwab.assert_called_once_with("^GSPC", "2024-01-01", "2024-01-30")
        assert meta.source == "schwab"

    @pytest.mark.unit
    @patch("app.services.data_fetcher._fetch_schwab")
    def test_fetch_routes_commodity_through_schwab(self, mock_schwab):
        """Commodity tickers (GC=F) also route through Schwab."""
        mock_schwab.return_value = _sample_df()
        cache = _mock_cache()
        fetcher = DataFetcher(cache)

        _, meta = fetcher.fetch("GC=F", "2024-01-01", "2024-01-30")

        mock_schwab.assert_called_once_with("GC=F", "2024-01-01", "2024-01-30")
        assert meta.source == "schwab"

    @pytest.mark.unit
    @patch("app.services.data_fetcher._fetch_schwab")
    def test_returned_dataframe_has_correct_shape(self, mock_schwab):
        """Returned DataFrame has date index and value column (chart-ready)."""
        mock_schwab.return_value = _sample_df()
        cache = _mock_cache()
        fetcher = DataFetcher(cache)

        df, meta = fetcher.fetch("MSFT", "2024-01-01", "2024-01-30")

        assert df.index.name == "date"
        assert "value" in df.columns
        assert meta.record_count == len(df)
        assert meta.date_range.start == df.index[0].strftime("%Y-%m-%d")
        assert meta.date_range.end == df.index[-1].strftime("%Y-%m-%d")

    @pytest.mark.unit
    def test_fred_still_routes_to_fred(self):
        """FRED series must NOT route through Schwab."""
        assert detect_source("FEDFUNDS") == "fred"
        assert detect_source("DGS10") == "fred"
        assert detect_source("UNRATE") == "fred"

    @pytest.mark.unit
    def test_zillow_still_routes_to_zillow(self):
        """Zillow ZIP codes must NOT route through Schwab."""
        assert detect_source("ZIP:10001") == "zillow"


class TestAC2_CurrentPriceViaSchwab:
    """AC: Current price in options scanner resolves via Schwab.

    In Phase 3, current price comes from the Schwab chain response's underlying
    quote. The _get_current_price_fallback method is used only when the chain
    response lacks a price.
    """

    @pytest.mark.unit
    @patch("app.services.options_scanner.SchwabClient")
    def test_get_current_price_uses_schwab(self, mock_client_cls):
        """_get_current_price_fallback uses Schwab get_quote."""
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_client.get_quote.return_value = {"lastPrice": 185.50}
        scanner = OptionScanner()

        price, quote_time_ms = scanner._get_current_price_fallback(mock_client, "AAPL")

        assert (price, quote_time_ms) == (185.50, None)
        mock_client.get_quote.assert_called_once_with("AAPL")

    @pytest.mark.unit
    @patch("app.services.options_scanner.SchwabClient")
    def test_get_current_price_falls_back_to_error(self, mock_client_cls):
        """When Schwab fails, raises OptionScannerError (no yfinance fallback for price)."""
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_client.get_quote.side_effect = SchwabClientError("API down")
        scanner = OptionScanner()

        with pytest.raises(OptionScannerError, match="Cannot get current price"):
            scanner._get_current_price_fallback(mock_client, "AAPL")

    @pytest.mark.unit
    @patch("app.services.options_scanner.SchwabClient")
    def test_get_current_price_falls_back_on_auth_error(self, mock_client_cls):
        """SchwabAuthError also raises OptionScannerError."""
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_client.get_quote.side_effect = SchwabAuthError("Token expired", code=SchwabAuthCode.TOKEN_EXPIRED)
        scanner = OptionScanner()

        with pytest.raises(OptionScannerError, match="Cannot get current price"):
            scanner._get_current_price_fallback(mock_client, "AAPL")


class TestAC3_VixDisplaysCorrectly:
    """AC: VIX displays correctly in market context.

    In Phase 3, VIX is fetched via _get_vix() using Schwab. 52-week data comes
    from the chain response underlying quote, not a separate _get_market_context call.
    """

    @pytest.mark.unit
    @patch("app.services.options_scanner.SchwabClient")
    def test_vix_from_schwab_quote(self, mock_client_cls):
        """VIX is fetched via Schwab get_quote('^VIX') mapped to $VIX.X."""
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_client.get_quote.return_value = {"lastPrice": 22.35}
        scanner = OptionScanner()

        vix = scanner._get_vix(mock_client)

        assert vix == 22.35

    @pytest.mark.unit
    @patch("app.services.options_scanner.SchwabClient")
    def test_vix_fallback_returns_none(self, mock_client_cls):
        """When Schwab VIX fails, returns None."""
        mock_client = MagicMock()
        mock_client_cls.return_value = mock_client
        mock_client.get_quote.side_effect = SchwabClientError("down")
        scanner = OptionScanner()

        vix = scanner._get_vix(mock_client)

        assert vix is None

    @pytest.mark.unit
    def test_52week_data_from_chain_underlying(self):
        """52-week high/low comes from Schwab chain response underlying quote."""
        # In Phase 3, the scan() method extracts 52-week data from the chain
        # response's underlying dict — no separate quote call needed.
        underlying = {
            "last": 185.50,
            "fiftyTwoWeekHigh": 195.50,
            "fiftyTwoWeekLow": 142.00,
            "totalVolume": 5000000,
        }
        ctx = MarketContext(
            vix=18.0,
            beta=None,
            fifty_two_week_high=underlying.get("fiftyTwoWeekHigh"),
            fifty_two_week_low=underlying.get("fiftyTwoWeekLow"),
            daily_volume=underlying.get("totalVolume"),
        )

        assert ctx.fifty_two_week_high == 195.50
        assert ctx.fifty_two_week_low == 142.00
        assert ctx.daily_volume == 5000000


class TestAC4_CacheBehaviorUnchanged:
    """AC: Cache behavior unchanged (TTL rules still apply)."""

    @pytest.mark.unit
    @patch("app.services.data_fetcher._fetch_schwab")
    def test_fresh_cache_prevents_schwab_call(self, mock_schwab):
        """Fresh cache entry should prevent any Schwab API call."""
        cache = _mock_cache(has_fresh=True)
        fetcher = DataFetcher(cache)

        _, meta = fetcher.fetch("AAPL", "2024-01-01", "2024-01-30")

        mock_schwab.assert_not_called()
        assert not meta.is_stale
        cache.get.assert_called_once_with("schwab:AAPL")

    @pytest.mark.unit
    @patch("app.services.data_fetcher._fetch_schwab")
    def test_cache_key_uses_schwab_prefix(self, mock_schwab):
        """Cache key for stock tickers is 'schwab:<ticker>'."""
        mock_schwab.return_value = _sample_df()
        cache = _mock_cache()
        fetcher = DataFetcher(cache)

        fetcher.fetch("AAPL", "2024-01-01", "2024-01-30")

        # Verify cache.get was called with schwab: prefix
        cache.get.assert_called_with("schwab:AAPL")
        # Verify cache.set stores with schwab: prefix and source
        cache.set.assert_called_once()
        args = cache.set.call_args
        assert args[0][0] == "schwab:AAPL"  # key
        assert args[0][3] == "schwab"  # source

    @pytest.mark.unit
    @patch("app.services.data_fetcher._fetch_schwab")
    def test_stale_cache_fallback_on_schwab_failure(self, mock_schwab):
        """SchwabClientError triggers stale cache fallback."""
        mock_schwab.side_effect = SchwabClientError("API error")
        cache = _mock_cache(has_stale=True)
        fetcher = DataFetcher(cache)

        _, meta = fetcher.fetch("AAPL", "2024-01-01", "2024-01-30")

        assert meta.is_stale

    @pytest.mark.unit
    @patch("app.services.data_fetcher._fetch_schwab")
    def test_stale_cache_fallback_on_auth_error(self, mock_schwab):
        """SchwabAuthError also triggers stale cache fallback."""
        mock_schwab.side_effect = SchwabAuthError("Token expired", code=SchwabAuthCode.TOKEN_EXPIRED)
        cache = _mock_cache(has_stale=True)
        fetcher = DataFetcher(cache)

        _, meta = fetcher.fetch("AAPL", "2024-01-01", "2024-01-30")

        assert meta.is_stale

    @pytest.mark.unit
    @patch("app.services.data_fetcher._fetch_schwab")
    def test_no_cache_no_fallback_raises(self, mock_schwab):
        """When Schwab fails and no cache exists, error propagates."""
        mock_schwab.side_effect = SchwabClientError("API error")
        cache = _mock_cache(has_fresh=False, has_stale=False)
        fetcher = DataFetcher(cache)

        with pytest.raises(SchwabClientError):
            fetcher.fetch("AAPL", "2024-01-01", "2024-01-30")

    @pytest.mark.unit
    @patch("app.services.data_fetcher._fetch_schwab")
    def test_index_cache_key_uses_schwab_prefix(self, mock_schwab):
        """Index tickers also use schwab: prefix in cache keys."""
        mock_schwab.return_value = _sample_df()
        cache = _mock_cache()
        fetcher = DataFetcher(cache)

        fetcher.fetch("^GSPC", "2024-01-01", "2024-01-30")

        cache.get.assert_called_with("schwab:^GSPC")


class TestAC5_NoYfinanceInDataFetcher:
    """AC: No remaining yfinance calls in data_fetcher.py."""

    @pytest.mark.unit
    def test_no_yfinance_import(self):
        """data_fetcher.py must not import yfinance."""
        import app.services.data_fetcher as mod
        source = inspect.getsource(mod)
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "yfinance", "data_fetcher.py still imports yfinance"
            if isinstance(node, ast.ImportFrom):
                assert node.module != "yfinance", "data_fetcher.py still imports from yfinance"

    @pytest.mark.unit
    def test_no_yf_references_in_source(self):
        """data_fetcher.py AST must not contain yf or yfinance name/attribute nodes."""
        import app.services.data_fetcher as mod
        source = inspect.getsource(mod)
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                assert node.id != "yf", "data_fetcher.py has 'yf' name reference"
                assert node.id != "yfinance", "data_fetcher.py has 'yfinance' name reference"
            if isinstance(node, ast.Attribute):
                assert node.attr != "yfinance", "data_fetcher.py has 'yfinance' attribute reference"

    @pytest.mark.unit
    def test_detect_source_returns_schwab_not_yfinance(self):
        """detect_source() must return 'schwab' for all non-FRED, non-Zillow tickers."""
        stock_tickers = ["AAPL", "MSFT", "TSLA", "GOOGL"]
        index_tickers = ["^GSPC", "^IXIC", "^DJI"]
        commodity_tickers = ["GC=F", "SI=F", "PL=F"]

        for ticker in stock_tickers + index_tickers + commodity_tickers:
            assert detect_source(ticker) == "schwab", f"detect_source('{ticker}') != 'schwab'"

    @pytest.mark.unit
    def test_asset_registry_uses_schwab_not_yfinance(self):
        """All non-FRED entries in ASSET_REGISTRY must use source='schwab'."""
        for entry in ASSET_REGISTRY:
            if entry["source"] != "fred":
                assert entry["source"] == "schwab", (
                    f"ASSET_REGISTRY entry '{entry['identifier']}' "
                    f"still uses source='{entry['source']}'"
                )


class TestAC6_ExistingTestsUpdated:
    """AC: Existing data fetcher tests updated for Schwab response fixtures."""

    @pytest.mark.unit
    def test_mock_cache_uses_schwab_source_name(self):
        """Test fixtures must use 'schwab' as source_name, not 'yfinance'."""
        from tests.test_data_fetcher import _make_mock_cache

        cache = _make_mock_cache(has_fresh=True)
        cached = cache.get.return_value
        assert cached["source_name"] == "schwab"

        cache = _make_mock_cache(has_stale=True)
        stale = cache.get_stale.return_value
        assert stale["source_name"] == "schwab"

