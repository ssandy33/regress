import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import patch, MagicMock

import pytest
import requests

from app.routers.health import _check_alpha_vantage
from app.services import alpha_vantage_client as av
from app.services import provider_status
from app.services.alpha_vantage_client import (
    get_cached_next_earnings_date,
    get_next_earnings_date,
    lookup_next_earnings_date,
    clear_cache,
)

# Patch DB cache for all tests — unit tests should not touch SQLite
_NO_DB = patch("app.services.alpha_vantage_client._read_db_cache", return_value=None)
_NO_DB_WRITE = patch("app.services.alpha_vantage_client._write_db_cache")


@pytest.fixture(autouse=True)
def _clear_cache():
    """Clear the in-memory cache and mock DB cache for each test."""
    clear_cache()
    with _NO_DB, _NO_DB_WRITE:
        yield
    clear_cache()


# The calendar covers every company, so one with only a few rows is rejected.
_OTHER_COMPANIES = [f"ZZ{n},Other Inc,2099-03-01,2098-12-31,,USD" for n in range(60)]


def _make_csv_response(dates: list[str]) -> str:
    """Build a CSV response like Alpha Vantage returns."""
    lines = ["symbol,name,reportDate,fiscalDateEnding,estimate,currency", *_OTHER_COMPANIES]
    for d in dates:
        lines.append(f"AAPL,Apple Inc,{d},2026-03-31,1.50,USD")
    return "\n".join(lines)


def _mock_resp(text: str) -> MagicMock:
    """Build a mock requests.Response with CSV content."""
    resp = MagicMock()
    resp.status_code = 200
    resp.text = text
    resp.headers = {"content-type": "text/csv"}
    resp.raise_for_status = MagicMock()
    return resp


class TestGetNextEarningsDate:
    @pytest.mark.unit
    @patch("app.services.alpha_vantage_client.settings")
    @patch("app.services.alpha_vantage_client.requests.get")
    def test_returns_next_future_date(self, mock_get, mock_settings):
        mock_settings.alpha_vantage_api_key = "test_key"

        future_date = (datetime.now().date() + timedelta(days=10)).strftime("%Y-%m-%d")
        past_date = (datetime.now().date() - timedelta(days=10)).strftime("%Y-%m-%d")

        mock_get.return_value = _mock_resp(_make_csv_response([past_date, future_date]))

        result = get_next_earnings_date("AAPL")
        assert result == future_date

    @pytest.mark.unit
    @patch("app.services.alpha_vantage_client.settings")
    @patch("app.services.alpha_vantage_client.requests.get")
    def test_returns_earliest_future_date(self, mock_get, mock_settings):
        mock_settings.alpha_vantage_api_key = "test_key"

        date1 = (datetime.now().date() + timedelta(days=30)).strftime("%Y-%m-%d")
        date2 = (datetime.now().date() + timedelta(days=10)).strftime("%Y-%m-%d")

        mock_get.return_value = _mock_resp(_make_csv_response([date1, date2]))

        result = get_next_earnings_date("AAPL")
        assert result == date2

    @pytest.mark.unit
    @patch("app.services.alpha_vantage_client.settings")
    @patch("app.services.alpha_vantage_client.requests.get")
    def test_returns_none_when_no_future_dates(self, mock_get, mock_settings):
        mock_settings.alpha_vantage_api_key = "test_key"

        past_date = (datetime.now().date() - timedelta(days=10)).strftime("%Y-%m-%d")

        mock_get.return_value = _mock_resp(_make_csv_response([past_date]))

        result = get_next_earnings_date("AAPL")
        assert result is None

    @pytest.mark.unit
    def test_returns_none_when_api_key_not_set(self):
        with patch("app.services.alpha_vantage_client.get_alpha_vantage_api_key", return_value=""):
            result = get_next_earnings_date("AAPL")
        assert result is None

    @pytest.mark.unit
    @patch("app.services.alpha_vantage_client.settings")
    @patch("app.services.alpha_vantage_client.requests.get")
    def test_returns_none_on_api_error(self, mock_get, mock_settings):
        mock_settings.alpha_vantage_api_key = "test_key"
        mock_get.side_effect = Exception("Connection timeout")

        result = get_next_earnings_date("AAPL")
        assert result is None

    @pytest.mark.unit
    @patch("app.services.alpha_vantage_client.settings")
    @patch("app.services.alpha_vantage_client.requests.get")
    def test_caches_result(self, mock_get, mock_settings):
        mock_settings.alpha_vantage_api_key = "test_key"

        future_date = (datetime.now().date() + timedelta(days=10)).strftime("%Y-%m-%d")
        mock_get.return_value = _mock_resp(_make_csv_response([future_date]))

        result1 = get_next_earnings_date("AAPL")
        result2 = get_next_earnings_date("AAPL")

        assert result1 == result2 == future_date
        assert mock_get.call_count == 1  # Only called once due to cache

    @pytest.mark.unit
    @patch("app.services.alpha_vantage_client.settings")
    @patch("app.services.alpha_vantage_client.requests.get")
    def test_returns_none_on_empty_csv(self, mock_get, mock_settings):
        mock_settings.alpha_vantage_api_key = "test_key"

        mock_get.return_value = _mock_resp(_make_csv_response([]))

        result = get_next_earnings_date("AAPL")
        assert result is None

    @pytest.mark.unit
    @patch("app.services.alpha_vantage_client.settings")
    @patch("app.services.alpha_vantage_client.requests.get")
    def test_returns_none_on_missing_report_date_header(self, mock_get, mock_settings):
        mock_settings.alpha_vantage_api_key = "test_key"

        resp = MagicMock()
        resp.status_code = 200
        resp.text = "symbol,name,fiscalDateEnding\nAAPL,Apple,2026-03-31\n"
        resp.headers = {"content-type": "text/csv"}
        resp.raise_for_status = MagicMock()
        mock_get.return_value = resp

        result = get_next_earnings_date("AAPL")
        assert result is None

    @pytest.mark.unit
    @patch("app.services.alpha_vantage_client.settings")
    @patch("app.services.alpha_vantage_client.requests.get")
    def test_does_not_cache_transient_failures(self, mock_get, mock_settings):
        mock_settings.alpha_vantage_api_key = "test_key"
        mock_get.side_effect = Exception("timeout")

        result1 = get_next_earnings_date("AAPL")
        assert result1 is None

        # Second call should retry (not served from cache)
        future_date = (datetime.now().date() + timedelta(days=10)).strftime("%Y-%m-%d")
        mock_get.side_effect = None
        mock_get.return_value = _mock_resp(_make_csv_response([future_date]))

        result2 = get_next_earnings_date("AAPL")
        assert result2 == future_date

    @pytest.mark.unit
    @patch("app.services.alpha_vantage_client.settings")
    @patch("app.services.alpha_vantage_client.requests.get")
    def test_detects_json_error_in_200_response(self, mock_get, mock_settings):
        mock_settings.alpha_vantage_api_key = "test_key"

        resp = MagicMock()
        resp.status_code = 200
        resp.headers = {"content-type": "application/json"}
        resp.json.return_value = {"Note": "API rate limit exceeded"}
        resp.raise_for_status = MagicMock()
        mock_get.return_value = resp

        result = get_next_earnings_date("AAPL")
        assert result is None


class TestNoYfinanceImportsAnywhere:
    """Verify yfinance is completely removed from the codebase.

    Comprehensive AST-based check lives in test_acceptance_phase4.py.
    These are smoke tests for the key files.
    """

    @pytest.mark.unit
    def test_no_yfinance_in_options_scanner(self):
        import ast
        import inspect
        import app.services.options_scanner as mod
        source = inspect.getsource(mod)
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "yfinance", "options_scanner.py still imports yfinance"
            if isinstance(node, ast.ImportFrom):
                assert node.module != "yfinance", "options_scanner.py still imports from yfinance"

    @pytest.mark.unit
    def test_no_yfinance_in_regression_router(self):
        import ast
        import inspect
        import app.routers.regression as mod
        source = inspect.getsource(mod)
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "yfinance", "regression.py still imports yfinance"
            if isinstance(node, ast.ImportFrom):
                if node.module and "yfinance" in node.module:
                    raise AssertionError("regression.py still imports from yfinance")

    @pytest.mark.unit
    def test_no_yfinance_in_health_router(self):
        import ast
        import inspect
        import app.routers.health as mod
        source = inspect.getsource(mod)
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name != "yfinance", "health.py still imports yfinance"
            if isinstance(node, ast.ImportFrom):
                if node.module and "yfinance" in node.module:
                    raise AssertionError("health.py still imports from yfinance")


class TestGetCachedNextEarningsDate:
    """Cache-hit-only helper (issue #146).

    Must never trigger a network call. The dashboard composition path relies
    on this guarantee to avoid blocking the request on Alpha Vantage.
    """

    @pytest.mark.unit
    def test_returns_none_when_cache_miss(self):
        # No in-memory entry; _read_db_cache is stubbed to None via the
        # module-level autouse fixture. The helper MUST NOT call requests.get.
        with patch("app.services.alpha_vantage_client.requests.get") as mock_get:
            result = get_cached_next_earnings_date("AAPL")
        assert result is None
        mock_get.assert_not_called()

    @pytest.mark.unit
    def test_returns_value_from_hot_cache(self):
        av._calendar = av._Calendar({"AAPL": "2099-06-15"}, datetime.now(timezone.utc))
        with patch("app.services.alpha_vantage_client.requests.get") as mock_get:
            result = get_cached_next_earnings_date("AAPL")
        assert result == "2099-06-15"
        mock_get.assert_not_called()

    @pytest.mark.unit
    def test_returns_none_when_hot_cache_expired(self):
        old = datetime.now(timezone.utc) - timedelta(hours=13)
        av._calendar = av._Calendar({"AAPL": "2099-06-15"}, old)
        with patch("app.services.alpha_vantage_client.requests.get") as mock_get:
            result = get_cached_next_earnings_date("AAPL")
        assert result is None
        mock_get.assert_not_called()

    @pytest.mark.unit
    def test_falls_back_to_db_cache(self):
        fresh = datetime.now(timezone.utc)
        with patch(
            "app.services.alpha_vantage_client._read_db_cache",
            return_value=({"AAPL": "2099-07-01"}, fresh),
        ):
            with patch("app.services.alpha_vantage_client.requests.get") as mock_get:
                result = get_cached_next_earnings_date("AAPL")
        assert result == "2099-07-01"
        mock_get.assert_not_called()


# ---------------------------------------------------------------------------
# Regression: cache by-symbol must store the full payload so a small-``n``
# request never poisons a later larger-``n`` request (CR #2, PR #283).
# Appended per the v1.1.0 worker convention — does not modify existing tests.
# ---------------------------------------------------------------------------


class TestGetIncomeStatementCacheNPoisoning:
    """The in-memory and DB caches must not cap entries to the first n quarters.

    Repro: first caller asks for ``n=2``; later caller asks for ``n=8`` and
    needs the same symbol — before CR #2 the cache stored the 2-element
    slice and the second caller got only 2 quarters back instead of 8.
    """

    def _make_quarterly_body(self, k: int) -> dict:
        """Build an AV ``INCOME_STATEMENT`` JSON body with ``k`` quarters."""
        return {
            "symbol": "SOFI",
            "quarterlyReports": [
                {
                    "fiscalDateEnding": f"2024-{(12 - i):02d}-31",
                    "totalRevenue": str(645000000 + i * 1000000),
                    "reportedEPS": "0.02",
                    "grossProfit": "277350000",
                    "operatingIncome": "25800000",
                }
                for i in range(k)
            ],
        }

    @pytest.mark.unit
    @patch(
        "app.services.alpha_vantage_client._write_income_db_cache",
        new=MagicMock(),
    )
    @patch(
        "app.services.alpha_vantage_client._read_income_db_cache",
        new=MagicMock(return_value=None),
    )
    @patch("app.services.alpha_vantage_client.get_alpha_vantage_api_key")
    @patch("app.services.alpha_vantage_client.requests.get")
    def test_small_n_then_large_n_returns_full_payload(self, mock_get, mock_key):
        from app.services.alpha_vantage_client import (
            get_income_statement,
            clear_income_cache,
        )

        clear_income_cache()
        mock_key.return_value = "test_key"

        body = self._make_quarterly_body(8)
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = body
        resp.raise_for_status = MagicMock()
        mock_get.return_value = resp

        # First call asks for 2; before CR #2 the cache kept only 2.
        first = get_income_statement("SOFI", n=2)
        assert first is not None
        assert len(first) == 2

        # Second call asks for 8 — must NOT re-fetch, must return 8 from cache.
        second = get_income_statement("SOFI", n=8)
        assert second is not None
        assert len(second) == 8
        # Exactly one upstream request — the second call was a cache hit.
        assert mock_get.call_count == 1
        clear_income_cache()


@pytest.mark.unit
@patch("app.services.alpha_vantage_client.settings")
@patch("app.services.alpha_vantage_client.requests.get")
def test_lookup_without_saving_stays_in_memory(mock_get, mock_settings):
    mock_settings.alpha_vantage_api_key = "test_key"
    future = (datetime.now().date() + timedelta(days=10)).strftime("%Y-%m-%d")
    mock_get.return_value = _mock_resp(_make_csv_response([future]))
    with patch("app.services.alpha_vantage_client._write_db_cache") as write:
        assert lookup_next_earnings_date("AAPL", save=False).date == future
        assert lookup_next_earnings_date("AAPL", save=False).status == "found"
    write.assert_not_called()
    mock_get.assert_called_once()


@pytest.mark.unit
@patch("app.services.alpha_vantage_client.get_alpha_vantage_api_key", return_value="test_key")
@patch("app.services.alpha_vantage_client.requests.get")
def test_lookup_says_why_there_is_no_date(mock_get, mock_key):
    mock_get.return_value = _mock_resp(_make_csv_response([]))
    assert lookup_next_earnings_date("NONE").status == "none_scheduled"
    mock_get.side_effect = TimeoutError
    av.clear_cache()
    assert lookup_next_earnings_date("DOWN").status == "lookup_failed"
    mock_key.return_value = ""
    assert lookup_next_earnings_date("NOKEY").status == "no_api_key"


# --- EARNINGS_CALENDAR refusals (always labelled application/x-download) ---

_CALENDAR_HEADER = "symbol,name,reportDate,fiscalDateEnding,estimate,currency,timeOfTheDay"
_REFUSED = "Alpha Vantage refused the request (refused)"


def _download(body: str) -> MagicMock:
    resp = _mock_resp(body)
    resp.headers = {"content-type": "application/x-download"}
    return resp


@pytest.fixture
def av_get():
    with (
        patch(
            "app.services.alpha_vantage_client.get_alpha_vantage_api_key", return_value="test_key"
        ),
        patch("app.services.alpha_vantage_client.requests.get") as get,
    ):
        yield get


def _calendar(*rows: str) -> str:
    return "\n".join([_CALENDAR_HEADER, *(f"{row}," for row in _OTHER_COMPANIES), *rows])


def _future(days: int = 10) -> str:
    return (datetime.now(timezone.utc).date() + timedelta(days=days)).isoformat()


@pytest.mark.unit
def test_calendar_with_a_date_is_found(av_get):
    row = f"AAL,AMERICAN AIRLINES GROUP INCORPORATED,{_future()},2026-12-31,-0.76,USD,"
    av_get.return_value = _download(_calendar(row))
    lookup = lookup_next_earnings_date("AAL")
    assert (lookup.status, lookup.date, lookup.detail) == ("found", _future(), None)
    assert provider_status.get_record(provider_status.ALPHA_VANTAGE).failure is None


@pytest.mark.unit
def test_share_class_separator_does_not_look_like_another_symbol(av_get):
    av_get.return_value = _download(_calendar(f"BRK-B,Berkshire,{_future()}"))
    assert lookup_next_earnings_date("BRK.B").status == "found"


@pytest.mark.unit
@pytest.mark.parametrize(
    "body, detail",
    [
        (f"{_CALENDAR_HEADER}\nI,n,f,o,r,m,a\n", _REFUSED),
        (f"{_CALENDAR_HEADER}\nN,o,t,e\n", _REFUSED),
        (_calendar("I,n,f,o,r,m,a"), _REFUSED),  # a junk row spoils even a full calendar
        (_CALENDAR_HEADER, "incomplete calendar (0 usable rows)"),
        (f"{_CALENDAR_HEADER}\nAAL,American,2099-01-26", "incomplete calendar (1 usable rows)"),
        (
            "\n".join([_CALENDAR_HEADER, *["AAL,American,soon"] * 60]),
            "incomplete calendar (0 usable rows)",
        ),
        ("<html>busy</html>", "malformed response"),
        ("", "malformed response"),
        (
            '{"Information": "We have detected your API key as SECRET and our standard API rate '
            'limit is 25 requests per day."}',
            "Alpha Vantage refused the request (rate_limited)",
        ),
        ('{"Note": "slow down"}', _REFUSED),
    ],
)
def test_refused_calendar_is_a_failure_and_is_not_cached(av_get, caplog, body, detail):
    av_get.return_value = _download(body)
    with patch("app.services.alpha_vantage_client._write_db_cache") as write:
        lookup = lookup_next_earnings_date("AAL")
        assert (lookup.status, lookup.date, lookup.detail) == ("lookup_failed", None, detail)
        assert provider_status.get_record(provider_status.ALPHA_VANTAGE).failure == "refused"
        assert lookup_next_earnings_date("AAL").detail == detail
    # A malformed answer is asked for again; a refusal is left alone for a while.
    assert av_get.call_count == (1 if "refused" in detail else 2)
    write.assert_not_called()
    assert "SECRET" not in caplog.text


@pytest.mark.unit
def test_network_error_is_a_failure_and_names_the_error(av_get):
    av_get.side_effect = requests.ConnectionError("https://host/?apikey=SECRET")
    lookup = lookup_next_earnings_date("AAL")
    assert (lookup.status, lookup.detail) == ("lookup_failed", "network error ConnectionError")
    assert provider_status.get_record(provider_status.ALPHA_VANTAGE).failure == "unreachable"


@pytest.mark.unit
@pytest.mark.parametrize("age_hours, calls", [(11, 0), (13, 1)])
def test_a_saved_calendar_is_used_for_12_hours(av_get, age_hours, calls):
    av_get.return_value = _download(_calendar(f"AAL,American,{_future(20)}"))
    saved = ({"AAL": _future(10)}, datetime.now(timezone.utc) - timedelta(hours=age_hours))
    with patch("app.services.alpha_vantage_client._read_db_cache", return_value=saved):
        assert lookup_next_earnings_date("AAL").date == _future(20 if calls else 10)
        assert lookup_next_earnings_date("NONE").status == "none_scheduled"
    assert av_get.call_count == calls


@pytest.mark.unit
def test_a_cached_date_that_has_passed_is_not_the_next_one(av_get):
    av._calendar = av._Calendar({"AAL": _future(-1)}, datetime.now(timezone.utc))
    assert lookup_next_earnings_date("AAL").status == "none_scheduled"
    av_get.assert_not_called()


@pytest.mark.unit
def test_one_request_covers_every_symbol(av_get):
    av_get.return_value = _download(
        _calendar(f"F,Ford,{_future(50)}", f"F,Ford,{_future(20)}", f"AAL,American,{_future(-3)}")
    )
    assert lookup_next_earnings_date("F").date == _future(20)
    assert lookup_next_earnings_date("AAL").status == "none_scheduled"
    av_get.assert_called_once()
    assert "symbol" not in av_get.call_args.kwargs["params"]


@pytest.mark.unit
@pytest.mark.parametrize("fails", [False, True])
def test_concurrent_lookups_share_one_request(av_get, fails):
    def slow(*_args, **_kwargs):
        time.sleep(0.2)
        if fails:
            raise requests.ConnectionError
        return _download(_calendar(f"F,Ford,{_future()}"))

    av_get.side_effect = slow
    with av.count_calls() as calls, ThreadPoolExecutor(4) as pool:
        lookups = [
            pool.submit(copy_context().run, lookup_next_earnings_date, "F") for _ in range(4)
        ]
        statuses = {lookup.result().status for lookup in lookups}
    assert statuses == {"lookup_failed" if fails else "found"}
    assert (av_get.call_count, calls.value) == (1, 1)


@pytest.mark.unit
@pytest.mark.parametrize(
    "dates, age, calls",
    [
        (["2026-10-22"], timedelta(days=6), 0),
        (["2026-10-22"], timedelta(days=8), 1),
        ([], timedelta(hours=23), 0),
        ([], timedelta(hours=25), 1),
    ],
)
def test_report_history_is_cached_for_a_week(av_get, dates, age, calls):
    av_get.side_effect = requests.ConnectionError
    av._earnings_history_cache["AAL"] = (dates, datetime.now(timezone.utc) - age)
    with patch("app.services.alpha_vantage_client._read_earnings_history_db_cache", return_value=None):
        history = av.lookup_historical_earnings("AAL")
    assert av_get.call_count == calls
    assert history.failure == ("lookup_failed: network error ConnectionError" if calls else None)


@pytest.mark.unit
@pytest.mark.parametrize(
    "body, expected",
    [
        (f"{_CALENDAR_HEADER}\nI,n,f,o,r,m,a\n", {"available": False, "error": _REFUSED}),
        ('{"Information": "Your key SECRET"}', {"available": False, "error": _REFUSED}),
        (_CALENDAR_HEADER, {"available": True, "error": None}),
        (f"{_CALENDAR_HEADER}\nAAPL,Apple,2099-01-26,,,USD,", {"available": True, "error": None}),
    ],
)
def test_health_probe_reads_the_calendar_the_same_way(av_get, body, expected):
    av_get.return_value = _download(body)
    assert _check_alpha_vantage() == expected


# --- Refusals: classified, never quoted, and backed off from ---

_RATE_LIMIT = (
    "We have detected your API key as SECRET and our standard API rate limit is 25 requests per "
    "day. Please subscribe to any of the premium plans to instantly remove all daily rate limits."
)
_BURST_LIMIT = (
    "Please consider spreading out your free API requests more sparingly (1 request per second). "
    "Subscribe to any of the premium plans to instantly unlock all premium endpoints."
)
_PREMIUM = "Thank you for using Alpha Vantage! This is a premium endpoint. Your key: SECRET"
_BAD_KEY = "the parameter apikey is invalid or missing. Please claim your free API key. SECRET"
_DEMO_KEY = "The **demo** API key is for demo purposes only."


@pytest.mark.unit
@pytest.mark.parametrize(
    "message, kind",
    [
        (_RATE_LIMIT, "rate_limited"),
        (_BURST_LIMIT, "rate_limited"),
        (_PREMIUM, "premium_only"),
        (_BAD_KEY, "invalid_key"),
        (_DEMO_KEY, "invalid_key"),
        ("Something new about SECRET", "refused"),
    ],
)
def test_classify_refusal(message, kind):
    assert av.classify_refusal(message) == kind


def _json(body) -> MagicMock:
    resp = _mock_resp("")
    resp.headers = {"content-type": "application/json"}
    resp.json.return_value = body
    return resp


@pytest.mark.unit
@pytest.mark.parametrize(
    "answer, kind",
    [
        ({"Information": _RATE_LIMIT}, "rate_limited"),
        ({"Information": _PREMIUM}, "premium_only"),
        ({"Error Message": _BAD_KEY}, "invalid_key"),
    ],
)
@pytest.mark.parametrize("call", [av.lookup_next_earnings_date, av.get_income_statement,
                                  av.get_historical_earnings, lambda _symbol: av.probe()])
def test_every_call_classifies_a_refusal_without_quoting_it(av_get, caplog, call, answer, kind):
    caplog.set_level("DEBUG")
    av_get.return_value = _json(answer)
    with (
        patch("app.services.alpha_vantage_client._read_income_db_cache", return_value=None),
        patch("app.services.alpha_vantage_client._read_earnings_history_db_cache", return_value=None),
    ):
        result = call("AAL")
    assert av.lookup_next_earnings_date("F").detail == f"Alpha Vantage refused the request ({kind})"
    av_get.assert_called_once()  # the second lookup was not sent
    for text in (str(result), caplog.text):
        assert "SECRET" not in text and "test_key" not in text


@pytest.mark.unit
def test_http_429_is_a_rate_limit(av_get):
    av_get.return_value = MagicMock(status_code=429)
    assert lookup_next_earnings_date("AAL").detail.endswith("(rate_limited)")


@pytest.mark.unit
def test_backoff_ends_after_15_minutes_or_with_a_new_key(av_get):
    av_get.return_value = _json({"Note": _RATE_LIMIT})
    lookup_next_earnings_date("AAL")
    lookup_next_earnings_date("AAL")
    assert av_get.call_count == 1

    av._last_refusal = replace(
        av._last_refusal, at=datetime.now(timezone.utc) - timedelta(minutes=15)
    )
    lookup_next_earnings_date("AAL")
    assert av_get.call_count == 2

    with patch("app.services.alpha_vantage_client.get_alpha_vantage_api_key", return_value="new"):
        lookup_next_earnings_date("AAL")
    assert av_get.call_count == 3


@pytest.mark.unit
def test_an_http_error_does_not_log_the_url(av_get, caplog):
    av_get.return_value.status_code = 500
    av_get.return_value.raise_for_status.side_effect = requests.HTTPError("https://x/?apikey=test_key")
    with patch("app.services.alpha_vantage_client._read_income_db_cache", return_value=None):
        assert av.get_income_statement("AAL") is None
    assert "HTTPError" in caplog.text and "test_key" not in caplog.text


@pytest.mark.unit
def test_a_report_date_of_the_wrong_type_is_malformed_not_a_crash(av_get):
    av_get.return_value = _json({"quarterlyEarnings": [{"reportedDate": 20270126}]})
    with patch("app.services.alpha_vantage_client._read_earnings_history_db_cache", return_value=None):
        assert av.get_historical_earnings("AAL") == []
    assert provider_status.get_record(provider_status.ALPHA_VANTAGE).failure == "refused"
