"""The live MCP smoke script against the real app (issue #502).

Proves its checks match what the server really returns. The unit tests use
hand-written payloads, which would not notice a change to the response shapes.
"""

import pytest

from app.services.schwab_client import SchwabClient, SchwabClientError
from scripts import mcp_live_smoke as smoke

from . import mcp_helpers as h


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setattr(SchwabClient, "get_quote", h.fake_quote)
    monkeypatch.setattr(SchwabClient, "get_option_chain", h.fake_chain)
    monkeypatch.setattr(SchwabClient, "get_accounts", h.fake_accounts)
    # Quotes must count as fresh whatever the time of day the suite runs.
    monkeypatch.setattr(
        "app.services.quote_freshness._sessions",
        lambda _year: ([h.datetime.min.replace(tzinfo=h.timezone.utc)],
                       [h.datetime.max.replace(tzinfo=h.timezone.utc)]),
    )
    with h.mcp_app(tmp_path, monkeypatch) as (client, sessions):
        h.seed(sessions)

        def post(url, body, headers):
            response = client.post(url, json=body, headers=headers)
            return response.status_code, response.text

        monkeypatch.setattr(smoke, "_post", post)
        valid_token = h.issue(sessions).access_token

        def _run(token=valid_token):
            config = smoke.Config(h.BASE_URL, token)
            report = smoke.Report(h.BASE_URL)
            smoke.run_smoke(config, report)
            return report

        yield _run


@pytest.mark.integration
def test_smoke_passes_against_the_real_server(run):
    report = run()
    assert [check for check in report.checks if check["errors"]] == []
    assert (report.status, len(report.checks), report.warnings) == ("passed", 9, [])


@pytest.mark.integration
def test_smoke_reports_a_schwab_outage(run, monkeypatch):
    def fail(*_args, **_kwargs):
        raise SchwabClientError("down")

    for name in ("get_quote", "get_option_chain", "get_accounts"):
        monkeypatch.setattr(SchwabClient, name, fail)
    report = run()
    assert report.status == "failed"
    failed = {check["name"]: " ".join(check["errors"]) for check in report.checks if check["errors"]}
    assert set(failed) == {"get_positions", "get_cash", "get_open_options", "scan_option_chain"}
    assert "quote_unavailable" in failed["get_positions"]
    assert "balances_unavailable" in failed["get_cash"]
    assert "chain_unavailable" in failed["get_open_options"]
    assert "scan_failed" in failed["scan_option_chain"]


@pytest.mark.integration
def test_smoke_reports_a_rejected_token(run):
    report = run(token="wrong")
    assert report.status == "failed"
    assert "invalid or expired" in report.checks[-1]["errors"][0]
