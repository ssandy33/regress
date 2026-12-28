"""Unit tests for the live MCP smoke script (issue #502). No network: ``_post`` is faked."""

import json
from datetime import datetime, timezone

import pytest

from scripts import mcp_live_smoke as smoke

TOKEN = "live-secret-token"
BASE_URL = "https://regress.example"
OUTAGES = [
    "schwab_not_connected",
    "schwab_sign_in_expired",
    "schwab_refresh_failed",
    "quote_unavailable",
    "chain_unavailable",
    "balances_unavailable",
    "scan_failed",
]


def _response(**fields) -> dict:
    return {
        "as_of": datetime.now(timezone.utc).isoformat(),
        "source": "Regress",
        "notes": [],
        "null_reasons": {},
        **fields,
    }


def _payloads() -> dict[str, dict]:
    connection = {"status": "ok", "expires_at": "2026-01-01T00:00:00+00:00", "null_reasons": {}}
    return {
        "get_rules": _response(
            rules={"risk": {"hard_max_loss_pct": None}},
            null_reasons={"rules.risk.hard_max_loss_pct": "not_set: this limit is turned off."},
        ),
        "get_positions": _response(
            positions=[
                {"ticker": "AAPL", "price_status": "live", "null_reasons": {}},
                {"ticker": "F", "price_status": "last_session", "null_reasons": {}},
            ],
            schwab_connection=connection,
        ),
        "get_cash": _response(
            accounts=[{"free_cash": None, "null_reasons": {"free_cash": "not_tracked: x"}}],
            schwab_connection=connection,
        ),
        "get_open_options": _response(
            options=[{"ticker": "F", "price_status": "last_session", "null_reasons": {}}]
        ),
        "get_trade_history": _response(
            start_date=None, trades=[], null_reasons={"start_date": "not_requested: x"}
        ),
        "get_connection_status": _response(connections=[connection]),
        "scan_option_chain": _response(
            results=[
                {
                    "ticker": "AAPL", "status": "scanned", "price_status": "live",
                    "candidates": [], "null_reasons": {},
                }
            ]
        ),
    }


class FakeServer:
    """Stands in for ``_post`` and records every request."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, dict, dict]] = []
        self.payloads = _payloads()
        self.unauthenticated_status = 401
        self.authenticated_status = 200
        self.tools = [
            {"name": name, "annotations": {"readOnlyHint": True}}
            for name in smoke.ALLOWED_READONLY_TOOLS
        ]
        self.result_override: dict | None = None

    def __call__(self, url, body, headers):
        self.requests.append((url, body, headers))
        if "Authorization" not in headers:
            return self.unauthenticated_status, "{}"
        if self.authenticated_status != 200:
            return self.authenticated_status, ""
        if body["method"] == "tools/list":
            result = {"tools": self.tools}
        else:
            result = self.result_override or {
                "isError": False,
                "structuredContent": self.payloads[body["params"]["name"]],
            }
        return 200, json.dumps({"jsonrpc": "2.0", "id": 1, "result": result})

    @property
    def called(self) -> list[str]:
        return [b["params"]["name"] for _, b, _ in self.requests if b["method"] == "tools/call"]


@pytest.fixture
def server(monkeypatch) -> FakeServer:
    fake = FakeServer()
    monkeypatch.setattr(smoke, "_post", fake)
    return fake


@pytest.fixture
def run(monkeypatch, tmp_path):
    """Run ``main`` and return ``(exit code, GITHUB_OUTPUT text, summary)``."""

    def _run(token=TOKEN, base_url=BASE_URL):
        output, summary = tmp_path / "output", tmp_path / "summary.json"
        monkeypatch.setenv("GITHUB_OUTPUT", str(output))
        monkeypatch.setenv("MCP_LIVE_BASE_URL", base_url)
        monkeypatch.setenv("MCP_LIVE_ACCESS_TOKEN", token)
        code = smoke.main(["--summary-file", str(summary)])
        return code, output.read_text(), json.loads(summary.read_text())

    return _run


# --- Read-only guard ---


@pytest.mark.unit
@pytest.mark.parametrize(
    "name", ["set_rules", "add_to_watchlist", "remove_from_watchlist", "unknown", "GET_RULES", ""]
)
def test_guard_refuses_other_tools_before_any_request(server, name):
    with pytest.raises(smoke.ReadOnlyViolationError):
        smoke.call_mcp_tool(name, {}, config=smoke.Config(BASE_URL, TOKEN))
    assert server.requests == []


@pytest.mark.unit
def test_allowlist_is_exactly_the_seven_read_only_tools():
    assert smoke.ALLOWED_READONLY_TOOLS == {
        "get_rules", "get_positions", "get_cash", "get_open_options",
        "get_trade_history", "scan_option_chain", "get_connection_status",
    }


@pytest.mark.unit
def test_guard_violation_fails_the_run(server, run, monkeypatch):
    def violate(config, _report):
        smoke.call_mcp_tool("set_rules", {}, config=config)

    monkeypatch.setattr(smoke, "_check_tools", violate)
    code, output, summary = run()
    assert (code, output) == (1, "status=failed\n")
    assert summary["checks"][-1]["name"] == "read-only guard"
    assert server.called == []


@pytest.mark.unit
@pytest.mark.parametrize("annotations", [{"readOnlyHint": False}, {}, None])
def test_tool_not_marked_read_only_stops_before_any_call(server, run, annotations):
    server.tools[0]["annotations"] = annotations
    assert run()[0] == 1
    assert server.called == []


# --- Unauthenticated boundary ---


@pytest.mark.unit
@pytest.mark.parametrize(("status", "passes"), [(401, True), (200, False), (404, False)])
def test_unauthenticated_request_must_get_401(server, status, passes):
    server.unauthenticated_status = status
    errors = smoke.check_unauthenticated(smoke.Config(BASE_URL, TOKEN))
    assert (errors == []) is passes
    [(url, _body, headers)] = server.requests
    assert url == f"{BASE_URL}/mcp"
    assert "Authorization" not in headers


# --- Skip ---


@pytest.mark.unit
@pytest.mark.parametrize("token", ["", "  "])
def test_missing_token_skips_with_exit_zero(server, run, capsys, token):
    code, output, summary = run(token=token)
    assert (code, output, summary["status"]) == (0, "status=skipped\n", "skipped")
    assert "::warning::MCP_LIVE_ACCESS_TOKEN is not set" in capsys.readouterr().out
    assert len(server.requests) == 1  # The 401 check still ran.


@pytest.mark.unit
def test_missing_token_still_fails_when_mcp_is_open(server, run):
    server.unauthenticated_status = 200
    code, output, _summary = run(token="")
    assert (code, output) == (1, "status=failed\n")


# --- Configuration and token safety ---


@pytest.mark.unit
def test_empty_base_url_uses_the_default(monkeypatch):
    monkeypatch.setenv("MCP_LIVE_BASE_URL", "")
    assert smoke.Config.from_env().base_url == smoke.DEFAULT_BASE_URL


@pytest.mark.unit
@pytest.mark.parametrize(
    "url", ["http://regress.example", "regress.example", "https://u:pw@regress.example", "https://["]
)
def test_unsafe_base_url_is_refused_before_any_request(server, run, capsys, url):
    code, output, summary = run(base_url=url)
    assert (code, output) == (1, "status=failed\n")
    assert server.requests == []
    assert "pw" not in capsys.readouterr().out + json.dumps(summary)


@pytest.mark.unit
def test_token_is_never_printed(run, capsys):
    # A line break makes http.client raise an error that quotes the whole header.
    # The header is checked before connecting to the address, which is unreachable anyway.
    token = "secret\nvalue"
    code, output, summary = run(token=token, base_url="https://127.0.0.1:1")
    printed = capsys.readouterr()
    seen = printed.out + printed.err + output + json.dumps(summary)
    assert code == 1
    assert "secret" not in seen
    assert "secret" not in repr(smoke.Config(BASE_URL, token))


@pytest.mark.unit
def test_redirects_are_not_followed():
    assert smoke._NoRedirect().redirect_request(None, None, 307, "", {}, "https://evil") is None


# --- price_status ---


@pytest.mark.unit
@pytest.mark.parametrize("status", ["live", "last_session", None])
def test_price_status_accepted(status):
    assert smoke.validate_price_status({"price_status": status}) == []


@pytest.mark.unit
@pytest.mark.parametrize("item", [{"price_status": "stale"}, {"price_status": "new"}, {}])
def test_price_status_rejected(item):
    assert len(smoke.validate_price_status(item)) == 1


@pytest.mark.unit
@pytest.mark.parametrize(
    ("tool", "field"),
    [
        ("get_positions", "positions"),
        ("get_open_options", "options"),
        ("scan_option_chain", "results"),
    ],
)
def test_stale_price_fails_the_run(server, run, tool, field):
    server.payloads[tool][field][0]["price_status"] = "stale"
    code, _output, summary = run()
    assert code == 1
    failed = [check for check in summary["checks"] if check["status"] == "failed"]
    assert [(c["name"], c["errors"]) for c in failed] == [
        (tool, [f"{field}[0].price_status is stale"])
    ]


# --- null_reasons ---


@pytest.mark.unit
@pytest.mark.parametrize(
    "payload",
    [
        {"end_date": None, "null_reasons": {"end_date": "not_requested: no end date."}},
        {"a": [{"b": None, "null_reasons": {"b": "no_shares: x"}}], "null_reasons": {}},
        {"rules": {"g": {"x": None}}, "null_reasons": {"rules.g.x": "not_set: off."}},
        {"notes": [], "null_reasons": {}},
    ],
)
def test_explained_nulls_are_accepted(payload):
    assert smoke.validate_null_reasons(payload) == []


@pytest.mark.unit
@pytest.mark.parametrize(
    ("payload", "path"),
    [
        ({"x": None, "null_reasons": {}}, "x"),
        ({"x": None, "null_reasons": {"x": ""}}, "x"),
        ({"x": None}, "x"),
        # A parent's reason does not cover a child that has its own null_reasons.
        ({"a": [{"x": None, "null_reasons": {}}], "null_reasons": {"x": "not_set: y"}}, "a[0].x"),
        ({"rules": {"g": {"x": None}}, "null_reasons": {"x": "not_set: y"}}, "rules.g.x"),
    ],
)
def test_unexplained_nulls_are_rejected(payload, path):
    assert smoke.validate_null_reasons(payload) == [f"{path} is null with no null_reasons entry"]


@pytest.mark.unit
@pytest.mark.parametrize("code", OUTAGES)
def test_outage_codes_are_rejected(code):
    payload = {"items": [{"x": None, "null_reasons": {"x": f"{code}: details."}}]}
    assert smoke.validate_null_reasons(payload) == [f"items[0].x is unavailable: {code}"]


# --- Other payload checks ---


@pytest.mark.unit
@pytest.mark.parametrize("state", ["expired", "not_connected"])
def test_broken_schwab_connection_fails(state):
    payload = _payloads()["get_connection_status"]
    payload["connections"][0]["status"] = state
    [error] = smoke.validate_payload("get_connection_status", payload)
    assert error.startswith(f"connections[0].status is {state}")


@pytest.mark.unit
@pytest.mark.parametrize("name", ["as_of", "source", "null_reasons", "positions"])
def test_missing_top_level_field_fails(name):
    payload = _payloads()["get_positions"]
    del payload[name]
    assert any(name in error for error in smoke.validate_payload("get_positions", payload))


@pytest.mark.unit
@pytest.mark.parametrize(
    "result", [{"isError": True, "structuredContent": {"a": 1}}, {"isError": False, "content": []}]
)
def test_tool_error_or_missing_structured_content_fails(server, result):
    server.result_override = result
    with pytest.raises(smoke.SmokeError):
        smoke.call_mcp_tool("get_rules", {}, config=smoke.Config(BASE_URL, TOKEN))


@pytest.mark.unit
@pytest.mark.parametrize("status", [401, 307, 500])
def test_http_error_fails_the_run(server, run, status):
    server.authenticated_status = status
    code, output, summary = run()
    assert (code, output) == (1, "status=failed\n")
    assert f"HTTP {status}" in summary["checks"][-1]["errors"][0]


@pytest.mark.unit
def test_responses_are_read_from_json_or_an_event_stream():
    message = {"jsonrpc": "2.0", "id": 1, "result": {}}
    text = json.dumps(message)
    assert smoke._parse_message(text) == message
    assert smoke._parse_message(f"event: message\ndata: {text}\n\n") == message
    with pytest.raises(smoke.SmokeError):
        smoke._parse_message("<html>")


# --- Full run ---


@pytest.mark.unit
def test_full_pass_calls_all_seven_tools(server, run, capsys):
    code, output, summary = run()
    assert (code, output, summary["status"]) == (0, "status=passed\n", "passed")
    assert set(server.called) == smoke.ALLOWED_READONLY_TOOLS
    assert len(server.called) == 7
    assert summary["warnings"] == []
    scan = next(b for _, b, _ in server.requests if b["params"].get("name") == "scan_option_chain")
    assert scan["params"]["arguments"] == {
        "tickers": ["AAPL", "F"], "strategy": "cash_secured_put",
    }
    seen = capsys.readouterr().out + json.dumps(summary)
    assert TOKEN not in seen
    assert "AAPL" not in seen


@pytest.mark.unit
def test_no_positions_scans_spy_and_warns_when_off_the_watchlist(server, run):
    reason = "not_on_watchlist: SPY is not on the watchlist."
    server.payloads["get_positions"]["positions"] = []
    server.payloads["scan_option_chain"]["results"] = [
        {"ticker": "SPY", "status": "not_scanned", "price_status": None,
         "null_reasons": {"price_status": reason}}
    ]
    code, output, summary = run()
    assert (code, output) == (0, "status=passed\n")
    assert server.requests[-1][1]["params"]["arguments"]["tickers"] == ["SPY"]
    assert "scanned nothing" in summary["warnings"][0]
