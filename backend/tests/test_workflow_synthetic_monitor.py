"""Scheduled synthetic monitoring of production (issue #509).

The workflow is parsed as YAML, and the alert steps are run for real against stubbed
``gh`` and ``curl`` commands.

Not automatable here: GitHub firing the schedule, and delivery of a Slack message.
"""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/synthetic-monitor.yml"
TEXT = WORKFLOW.read_text()
# BaseLoader keeps the `on:` key a string; YAML 1.1 reads it as True.
CONFIG = yaml.load(TEXT, Loader=yaml.BaseLoader)
JOBS = CONFIG["jobs"]
ALERT_STEPS = JOBS["alert"]["steps"]


def _step(name: str) -> dict:
    return next(step for step in ALERT_STEPS if step["name"] == name)


def _run(tmp_path: Path, step: str, env: dict, stubs: dict[str, str] | None = None):
    """Run one alert step in bash, with ``stubs`` first on the PATH."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (stubs or {}).items():
        (bin_dir / name).write_text(f"#!/bin/bash\n{body}\n")
        (bin_dir / name).chmod(0o755)
    return subprocess.run(
        ["bash", "-e", "-c", _step(step)["run"]],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
        env={"PATH": f"{bin_dir}:{os.environ['PATH']}", "LOG": str(tmp_path / "log"),
             "GITHUB_ENV": str(tmp_path / "github_env"), **env},
    )


# --- Structure and triggers ---


@pytest.mark.unit
def test_workflow_is_valid_yaml():
    workflow = yaml.safe_load(TEXT)
    assert workflow["name"]
    assert set(workflow["jobs"]) == {"check-prod", "alert"}


@pytest.mark.unit
def test_runs_every_two_hours_on_weekdays_and_on_demand():
    assert set(CONFIG["on"]) == {"schedule", "workflow_dispatch"}
    [schedule] = CONFIG["on"]["schedule"]
    minute, hours, day, month, weekdays = schedule["cron"].split()
    assert (minute, day, month, weekdays) == ("0", "*", "*", "1-5")
    assert [int(hour) for hour in hours.split(",")] == [14, 16, 18, 20]


@pytest.mark.unit
@pytest.mark.parametrize("utc_offset", [-4, -5], ids=["EDT", "EST"])
def test_schedule_covers_market_hours_all_year(utc_offset):
    hours = CONFIG["on"]["schedule"][0]["cron"].split()[1].split(",")
    eastern = [int(hour) + utc_offset for hour in hours]
    assert eastern[0] in (9, 10) and eastern[-1] in (15, 16)  # The market is open 9:30-16:00.


@pytest.mark.unit
def test_concurrency_and_permissions():
    assert CONFIG["concurrency"] == {
        "group": "synthetic-monitor-prod", "cancel-in-progress": "false",
    }
    assert CONFIG["permissions"] == {"contents": "read", "issues": "write"}
    assert all("permissions" not in job for job in JOBS.values())


# --- The check ---


@pytest.mark.unit
def test_checks_production_with_the_mcp_smoke():
    job = JOBS["check-prod"]
    assert job["uses"] == "./.github/workflows/_post-deploy-verify.yml"
    assert job["secrets"] == "inherit"
    assert job["with"] == {
        "environment": "production",
        "base_url": "https://regression.shawnjsandy.com",
        "run_mcp_smoke": "true",
    }


@pytest.mark.unit
def test_never_deploys_or_rolls_back():
    assert "_deploy-ssh.yml" not in TEXT
    assert "rollback" not in TEXT.lower()
    assert [job["uses"] for job in JOBS.values() if "uses" in job] == [
        "./.github/workflows/_post-deploy-verify.yml"
    ]


# --- The alert ---


@pytest.mark.unit
def test_alerts_only_on_a_failed_check():
    # Exact, so that no clause for 'skipped', 'passed' or an empty status can be added.
    assert JOBS["alert"]["if"] == (
        "${{ !cancelled() && needs.check-prod.outputs.overall_status == 'failed' }}"
    )
    assert JOBS["alert"]["needs"] == ["check-prod"]


@pytest.mark.unit
def test_alert_text(tmp_path):
    env = {"MCP": "failed", "PLAYWRIGHT": "skipped", "RUN_URL": "https://run.test/1"}
    result = _run(tmp_path, "Write the alert", env)
    assert result.returncode == 0, result.stderr
    text = (tmp_path / "github_env").read_text()
    for part in ("MCP failed", "Playwright skipped", "Schwab sign-in expiry", "stale prices",
                 "provider outage", "https://run.test/1"):
        assert part in text


@pytest.mark.unit
@pytest.mark.parametrize(
    ("webhook", "curl_exit", "called"),
    [("", 0, False), ("https://hook.test/x", 0, True), ("https://hook.test/x", 22, True)],
    ids=["unset", "delivered", "slack-down"],
)
def test_slack_never_fails_the_job(tmp_path, webhook, curl_exit, called):
    env = {"SLACK_WEBHOOK_URL": webhook, "ALERT_TITLE": 'A "title"', "ALERT_BODY": "- one\n- two"}
    result = _run(tmp_path, "Post to Slack", env, {"curl": f'cat > "$LOG"; exit {curl_exit}'})
    assert result.returncode == 0, result.stderr
    log = tmp_path / "log"
    assert log.exists() == called
    if called:
        text = json.loads(log.read_text())["text"]
        assert 'A "title"' in text and "<#C0CNRBEUDCY|bot-reports>" in text
        assert text.endswith("- one\n- two")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("open_issues", "expected", "unexpected"),
    [
        ([], "issue create", "issue comment"),
        ([{"number": 7}], "issue comment 7", "issue create"),
    ],
    ids=["none-open", "one-open"],
)
def test_alert_issue_is_reused_while_open(tmp_path, open_issues, expected, unexpected):
    (tmp_path / "issues.json").write_text(json.dumps(open_issues))
    gh = 'echo "$*" >> "$LOG"; if [ "$1 $2" = "issue list" ]; then cat issues.json; fi'
    env = {"ALERT_TITLE": "Monitor failed", "ALERT_BODY": "details", "OWNER": "owner"}
    result = _run(tmp_path, "Open or update the alert issue", env, {"gh": gh})
    assert result.returncode == 0, result.stderr
    calls = (tmp_path / "log").read_text()
    assert "issue list --state open --label synthetic-monitor-alert" in calls
    assert unexpected not in calls
    last_call = calls.splitlines()[-1]
    assert last_call.startswith(expected) and "details" in last_call
    if expected == "issue create":
        assert "--label synthetic-monitor-alert --assignee owner" in last_call


@pytest.mark.unit
def test_alert_leaves_the_run_red(tmp_path):
    assert ALERT_STEPS[-1]["name"] == "Mark the run as failed"
    assert ALERT_STEPS[-1]["if"] == "always()"
    assert _run(tmp_path, "Mark the run as failed", {}).returncode == 1
