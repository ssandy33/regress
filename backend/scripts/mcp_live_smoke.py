"""Live, strictly read-only smoke test for the Regress MCP server (issue #502).

Runs after a deploy, against ``{MCP_LIVE_BASE_URL}/mcp``:

1. An unauthenticated request must get HTTP 401. This always runs.
2. With ``MCP_LIVE_ACCESS_TOKEN`` set, every read-only tool is called and its data
   checked: no error, no stale price, no unexplained null, no Schwab outage.
   Without a token this part is skipped with a warning and the exit code is 0.

It cannot write. ``call_mcp_tool`` refuses any tool outside
``ALLOWED_READONLY_TOOLS`` before a request is made.

Deploy logs may be public, so output holds field paths and reason codes only: never
the token, a response body, a ticker or an amount.

``MCP_LIVE_ACCESS_TOKEN`` must be an access token, which the server expires after an
hour. Never store a refresh token for this: they are single-use, and replaying one
revokes the sign-in.

Only the standard library is used, so a CI runner needs no install step::

    cd backend && python -m scripts.mcp_live_smoke [--summary-file smoke.json]

Exit codes: 0 passed or skipped, 1 failed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlsplit

DEFAULT_BASE_URL = "https://regression.shawnjsandy.com"
TIMEOUT_SECONDS = 90
MAX_SCAN_TICKERS = 3  # Each scanned ticker can use up one Alpha Vantage lookup.
MAX_PRINTED_ERRORS = 10

ALLOWED_READONLY_TOOLS = frozenset(
    {
        "get_rules",
        "get_positions",
        "get_cash",
        "get_open_options",
        "get_trade_history",
        "scan_option_chain",
        "get_connection_status",
    }
)

ACCEPTED_PRICE_STATUSES = frozenset({"live", "last_session"})

# ``null_reasons`` codes that mean something is broken, not that a value doesn't apply.
OUTAGE_CODES = frozenset(
    {
        "schwab_not_connected",
        "schwab_sign_in_expired",
        "schwab_refresh_failed",
        "not_connected",
        "quote_unavailable",
        "chain_unavailable",
        "balances_unavailable",
        "no_accounts",
        "scan_failed",
    }
)
BROKEN_CONNECTION_STATES = frozenset({"expired", "not_connected"})

# The field holding each tool's data, its type, and whether it may be empty. A new
# account can have no positions, options or trades.
_DATA_FIELDS: dict[str, tuple[str, type, bool]] = {
    "get_rules": ("rules", dict, False),
    "get_positions": ("positions", list, True),
    "get_cash": ("accounts", list, True),
    "get_open_options": ("options", list, True),
    "get_trade_history": ("trades", list, True),
    "get_connection_status": ("connections", list, False),
    "scan_option_chain": ("results", list, False),
}
_PRICED_TOOLS = frozenset({"get_positions", "get_open_options", "scan_option_chain"})


class ReadOnlyViolationError(RuntimeError):
    """A tool outside the allowlist was requested. Aborts the run."""


class SmokeError(Exception):
    """A failed check. The message is always safe to print."""


@dataclass(frozen=True)
class Config:
    base_url: str
    token: str = field(default="", repr=False)

    @classmethod
    def from_env(cls) -> Config:
        # An unset GitHub secret or variable arrives as an empty string.
        base_url = os.environ.get("MCP_LIVE_BASE_URL", "").strip() or DEFAULT_BASE_URL
        return cls(base_url.rstrip("/"), os.environ.get("MCP_LIVE_ACCESS_TOKEN", "").strip())

    def validate(self) -> None:
        """Refuse a URL that would send the token in clear text."""
        try:
            url = urlsplit(self.base_url)
            host = url.hostname
        except ValueError:
            raise SmokeError("MCP_LIVE_BASE_URL is not a valid URL.") from None
        local = url.scheme == "http" and host in ("localhost", "127.0.0.1", "::1")
        if not host or not (url.scheme == "https" or local):
            raise SmokeError("MCP_LIVE_BASE_URL must be an https:// URL.")
        if "@" in url.netloc or url.query or url.fragment:
            raise SmokeError("MCP_LIVE_BASE_URL must not hold credentials, a query or a fragment.")


@dataclass
class Report:
    base_url: str
    status: str = "failed"
    checks: list[dict] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def add(self, name: str, errors: list[str]) -> None:
        self.checks.append(
            {"name": name, "status": "failed" if errors else "passed", "errors": errors}
        )
        print(f"{'FAIL' if errors else 'ok  '} {name}")
        for error in errors[:MAX_PRINTED_ERRORS]:
            _annotate("error", f"{name}: {error}")
        if len(errors) > MAX_PRINTED_ERRORS:
            print(f"     ... and {len(errors) - MAX_PRINTED_ERRORS} more")

    def warn(self, message: str) -> None:
        self.warnings.append(message)
        _annotate("warning", message)

    @property
    def failed(self) -> bool:
        return not self.checks or any(check["status"] == "failed" for check in self.checks)


def _annotate(level: str, message: str) -> None:
    escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::{level}::{escaped}")


# --- HTTP ---


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would otherwise forward the bearer token to wherever a redirect points."""

    def redirect_request(self, *_args, **_kwargs):
        return None


def _post(url: str, body: dict, headers: dict[str, str]) -> tuple[int, str]:
    """POST JSON and return ``(status, text)``. Network errors never quote the request."""
    try:
        request = urllib.request.Request(
            url, data=json.dumps(body).encode(), headers=headers, method="POST"
        )
        opener = urllib.request.build_opener(_NoRedirect)
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, ""
    except Exception as exc:  # noqa: BLE001 — an invalid-header error quotes the token.
        raise SmokeError(f"request failed ({type(exc).__name__})") from None


def _send(config: Config, method: str, params: dict, *, authenticated: bool) -> tuple[int, str]:
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "User-Agent": "mcp-live-smoke",
    }
    if authenticated:
        headers["Authorization"] = f"Bearer {config.token}"
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    return _post(f"{config.base_url}/mcp", body, headers)


def _parse_message(text: str) -> dict:
    """Read the JSON-RPC response from a JSON body or an event stream."""
    candidates = [text]
    if not text.lstrip().startswith("{"):
        candidates = [line[5:] for line in text.splitlines() if line.startswith("data:")]
    for candidate in candidates:
        try:
            message = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(message, dict) and ("result" in message or "error" in message):
            return message
    raise SmokeError("the response is not a JSON-RPC message")


def _rpc_result(config: Config, method: str, params: dict) -> dict:
    status, text = _send(config, method, params, authenticated=True)
    if status == 401:
        raise SmokeError(
            "HTTP 401: MCP_LIVE_ACCESS_TOKEN is invalid or expired (access tokens last an hour)"
        )
    if not 200 <= status < 300:
        raise SmokeError(f"HTTP {status}")
    message = _parse_message(text)
    if message.get("error") is not None:
        raise SmokeError("JSON-RPC error")
    if not isinstance(message.get("result"), dict):
        raise SmokeError("the JSON-RPC result is not an object")
    return message["result"]


def call_mcp_tool(
    tool_name: str, arguments: dict | None = None, *, config: Config | None = None
) -> dict:
    """Call one read-only tool and return its ``structuredContent``.

    The allowlist is checked first, so a refused tool never causes a request.
    """
    if tool_name not in ALLOWED_READONLY_TOOLS:
        raise ReadOnlyViolationError(f"{tool_name!r} is not an allowed read-only tool")
    if config is None:
        config = Config.from_env()
        config.validate()
    result = _rpc_result(
        config, "tools/call", {"name": tool_name, "arguments": arguments or {}}
    )
    if result.get("isError"):
        raise SmokeError("the tool returned isError")
    content = result.get("structuredContent")
    if not isinstance(content, dict) or not content:
        raise SmokeError("the tool returned no structuredContent")
    return content


# --- Validators: each returns a list of errors ---


def _reason_code(reason: object) -> str:
    """Return the code from ``"code: explanation"``, or "" if there isn't one."""
    match = re.match(r"([a-z][a-z0-9_]*)\s*(?::|$)", reason) if isinstance(reason, str) else None
    return match.group(1) if match else ""


def validate_price_status(item: dict, path: str = "item") -> list[str]:
    """Check a priced item. A null status is left to :func:`validate_null_reasons`."""
    if "price_status" not in item:
        return [f"{path}.price_status is missing"]
    status = item["price_status"]
    if status is None or status in ACCEPTED_PRICE_STATUSES:
        return []
    return [f"{path}.price_status is {'stale' if status == 'stale' else 'not a known value'}"]


def validate_null_reasons(payload: dict, path: str = "") -> list[str]:
    """Check that every null is explained and that no reason is an outage.

    Each object with its own ``null_reasons`` explains its own fields by name. A null
    in a plain nested object belongs to the nearest one above it, by dotted path:
    ``get_rules`` uses ``rules.risk.hard_max_loss_pct``.
    """
    errors: list[str] = []

    def visit(value: object, full: str, reasons: dict, relative: str) -> None:
        if isinstance(value, dict):
            if "null_reasons" in value:
                reasons, relative = value["null_reasons"], ""
                if not isinstance(reasons, dict):
                    errors.append(f"{_join(full, 'null_reasons')} is not an object")
                    reasons = {}
                for name, reason in reasons.items():
                    code = _reason_code(reason)
                    if code in OUTAGE_CODES:
                        errors.append(f"{_join(full, name)} is unavailable: {code}")
            for key, child in value.items():
                if key != "null_reasons":
                    visit(child, _join(full, key), reasons, _join(relative, key))
        elif isinstance(value, list):
            for index, child in enumerate(value):
                visit(child, f"{full}[{index}]", reasons, f"{relative}[{index}]")
        elif value is None and not _reason_code(reasons.get(relative)):
            errors.append(f"{full} is null with no null_reasons entry")

    visit(payload, path, {}, "")
    return errors


def _join(prefix: str, name: str) -> str:
    return f"{prefix}.{name}" if prefix else name


def validate_connection(connection: object, path: str) -> list[str]:
    """An expired sign-in has a known expiry, so no null reason would report it."""
    if not isinstance(connection, dict) or not connection.get("status"):
        return [f"{path}.status is missing"]
    if connection["status"] in BROKEN_CONNECTION_STATES:
        return [f"{path}.status is {connection['status']}: reconnect Schwab in Regress settings"]
    return []


def validate_payload(tool_name: str, payload: dict) -> list[str]:
    """Run every check that applies to one tool's response."""
    errors: list[str] = []
    try:
        datetime.fromisoformat(payload["as_of"])
    except (KeyError, TypeError, ValueError):
        errors.append("as_of is missing or not a timestamp")
    if not isinstance(payload.get("source"), str) or not payload["source"].strip():
        errors.append("source is missing or empty")
    if "null_reasons" not in payload:
        errors.append("null_reasons is missing")

    name, kind, may_be_empty = _DATA_FIELDS[tool_name]
    data = payload.get(name)
    if not isinstance(data, kind):
        errors.append(f"{name} is missing or has the wrong type")
    elif not data and not may_be_empty:
        errors.append(f"{name} is empty")
    elif kind is list:
        for index, item in enumerate(data):
            path = f"{name}[{index}]"
            if not isinstance(item, dict):
                errors.append(f"{path} is not an object")
                continue
            if "null_reasons" not in item:
                errors.append(f"{path}.null_reasons is missing")
            if tool_name in _PRICED_TOOLS:
                errors += validate_price_status(item, path)
            if tool_name == "get_connection_status":
                errors += validate_connection(item, path)

    if tool_name in ("get_positions", "get_cash"):
        errors += validate_connection(payload.get("schwab_connection"), "schwab_connection")
    return errors + validate_null_reasons(payload)


# --- The run ---


def check_unauthenticated(config: Config) -> list[str]:
    status, _text = _send(config, "tools/list", {}, authenticated=False)
    return [] if status == 401 else [f"expected HTTP 401 without a token, got {status}"]


def check_tool_list(config: Config) -> list[str]:
    """Every tool this script calls must be offered and marked read-only."""
    tools = _rpc_result(config, "tools/list", {}).get("tools")
    offered = {
        tool.get("name"): tool.get("annotations") or {}
        for tool in (tools if isinstance(tools, list) else [])
        if isinstance(tool, dict)
    }
    errors = []
    for name in sorted(ALLOWED_READONLY_TOOLS):
        if name not in offered:
            errors.append(f"{name} is not offered")
        elif offered[name].get("readOnlyHint") is not True:
            errors.append(f"{name} is not marked read-only")
    return errors


def _scan_tickers(positions: dict) -> list[str]:
    items = positions.get("positions")
    tickers = [
        item["ticker"]
        for item in (items if isinstance(items, list) else [])
        if isinstance(item, dict) and isinstance(item.get("ticker"), str)
    ]
    return list(dict.fromkeys(tickers))[:MAX_SCAN_TICKERS] or ["SPY"]


def _attempt(report: Report, name: str, check) -> bool:
    """Record one check. Only expected failures are caught here."""
    try:
        errors = check()
    except SmokeError as exc:
        errors = [str(exc)]
    report.add(name, errors)
    return not errors


def _check_tools(config: Config, report: Report) -> None:
    if not _attempt(report, "tools/list", lambda: check_tool_list(config)):
        return

    payloads: dict[str, dict] = {}

    def check(tool_name: str, arguments: dict) -> None:
        def run() -> list[str]:
            payloads[tool_name] = call_mcp_tool(tool_name, arguments, config=config)
            return validate_payload(tool_name, payloads[tool_name])

        _attempt(report, tool_name, run)

    for tool_name in (
        "get_rules",
        "get_connection_status",
        "get_positions",
        "get_cash",
        "get_open_options",
        "get_trade_history",
    ):
        check(tool_name, {})
    tickers = _scan_tickers(payloads.get("get_positions", {}))
    check("scan_option_chain", {"tickers": tickers, "strategy": "cash_secured_put"})

    connections = payloads.get("get_connection_status", {}).get("connections")
    if isinstance(connections, list) and any(
        isinstance(item, dict) and item.get("status") == "expiring_soon" for item in connections
    ):
        report.warn("The Schwab sign-in expires within 2 days. Reconnect it in Regress settings.")
    results = payloads.get("scan_option_chain", {}).get("results")
    if isinstance(results, list) and not any(
        isinstance(item, dict) and item.get("status") == "scanned" for item in results
    ):
        report.warn(
            "scan_option_chain responded but scanned nothing, so live chains were not checked. "
            "Only watchlist tickers can be scanned."
        )


def run_smoke(config: Config, report: Report) -> None:
    """Run the checks and set ``report.status``."""
    config.validate()
    _attempt(report, "unauthenticated request", lambda: check_unauthenticated(config))
    if config.token:
        _check_tools(config, report)
    else:
        report.warn("MCP_LIVE_ACCESS_TOKEN is not set, so the MCP tool checks were skipped.")
    if report.failed:
        report.status = "failed"
    else:
        report.status = "passed" if config.token else "skipped"


def _write_results(report: Report, summary_file: str | None) -> None:
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as handle:
            handle.write(f"status={report.status}\n")
    if summary_file:
        summary = {
            "status": report.status,
            "base_url": report.base_url,
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "checks": report.checks,
            "warnings": report.warnings,
        }
        with open(summary_file, "w", encoding="utf-8") as handle:
            json.dump(summary, handle, indent=2)
            handle.write("\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only smoke test for a live MCP server.")
    parser.add_argument("--summary-file", help="also write the results to this file as JSON")
    args = parser.parse_args(argv)

    config = Config.from_env()
    report = Report(base_url=config.base_url)
    try:
        run_smoke(config, report)
    except SmokeError as exc:
        report.base_url = ""  # Rejected, and it may hold credentials.
        report.add("configuration", [str(exc)])
    except ReadOnlyViolationError as exc:
        report.add("read-only guard", [str(exc)])
    except Exception as exc:  # noqa: BLE001 — a traceback could print the token.
        report.add("smoke test", [f"unexpected {type(exc).__name__}"])
    _write_results(report, args.summary_file)
    print(f"MCP live smoke: {report.status}")
    return 1 if report.status == "failed" else 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
