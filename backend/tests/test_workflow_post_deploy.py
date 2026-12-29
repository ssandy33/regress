"""Post-deploy verification, rollback, alerts (issue #504) and the QA gate (issue #505).

The workflows are parsed as YAML, and the shell that decides whether and where to
roll back is run for real against stubbed ``gh`` and ``curl`` commands.

Not automatable here: a real rollback on the server, and delivery of a Slack message.
"""

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
VERIFY_WORKFLOW = "./.github/workflows/_post-deploy-verify.yml"
FAILED_GUARD = "needs.verify-prod.outputs.overall_status == 'failed'"


def _load(name: str) -> dict:
    # BaseLoader keeps the `on:` key a string; YAML 1.1 reads it as True.
    return yaml.load((WORKFLOWS / name).read_text(), Loader=yaml.BaseLoader)


JOBS = _load("deploy.yml")["jobs"]
VERIFY = _load("_post-deploy-verify.yml")


def _condition(job: str) -> str:
    return " ".join(JOBS[job]["if"].split())


def _script(steps: list[dict], name: str) -> str:
    return next(step["run"] for step in steps if step.get("name") == name)


def _run(tmp_path: Path, script: str, env: dict, stubs: dict[str, str] | None = None):
    """Run a workflow step. Returns the process and what it wrote to each GitHub file."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in (stubs or {}).items():
        (bin_dir / name).write_text(f"#!/bin/bash\n{body}\n")
        (bin_dir / name).chmod(0o755)
    files = {key: tmp_path / key for key in ("GITHUB_OUTPUT", "GITHUB_ENV", "GITHUB_STEP_SUMMARY")}
    for path in files.values():
        path.write_text("")
    result = subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=tmp_path, capture_output=True, text=True, timeout=30,
        env={"PATH": f"{bin_dir}:{os.environ['PATH']}", "LOG": str(tmp_path / "log"),
             **{key: str(path) for key, path in files.items()}, **env},
    )
    return result, {key: path.read_text() for key, path in files.items()}


def _outputs(text: str) -> dict:
    return dict(line.split("=", 1) for line in text.splitlines())


# --- Structure ---


@pytest.mark.unit
@pytest.mark.parametrize("name", ["deploy.yml", "_post-deploy-verify.yml"])
def test_workflow_is_valid_yaml(name):
    workflow = yaml.safe_load((WORKFLOWS / name).read_text())
    assert workflow["name"] and workflow["jobs"]


@pytest.mark.unit
def test_verify_workflow_interface():
    call = VERIFY["on"]["workflow_call"]
    assert {name for name, spec in call["inputs"].items() if spec["required"] == "true"} == {
        "environment", "base_url",
    }
    assert call["inputs"]["run_mcp_smoke"]["default"] == "false"
    assert "deployed_ref" in call["inputs"]
    assert set(call["secrets"]) == {
        "MCP_LIVE_ACCESS_TOKEN", "LIVE_SESSION_COOKIE", "LIVE_SESSION_COOKIE_NAME",
        "LIVE_STORAGE_STATE_B64", "SLACK_WEBHOOK_URL",
    }
    assert all(secret["required"] == "false" for secret in call["secrets"].values())
    assert set(call["outputs"]) == {"overall_status", "mcp_status", "playwright_status"}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("job", "deploy_job", "environment", "base_url", "mcp"),
    [
        ("verify-qa", "deploy-qa", "qa", "https://qa.regression.shawnjsandy.com", "false"),
        ("verify-prod", "deploy-prod", "production", "https://regression.shawnjsandy.com", "true"),
    ],
)
def test_verify_runs_after_deploy(job, deploy_job, environment, base_url, mcp):
    assert JOBS[job]["needs"] == [deploy_job]
    assert "if" not in JOBS[job]  # so it is skipped unless the deploy succeeded
    assert JOBS[job]["uses"] == VERIFY_WORKFLOW
    assert JOBS[job]["secrets"] == "inherit"
    inputs = JOBS[job]["with"]
    assert (inputs["environment"], inputs["base_url"], inputs["run_mcp_smoke"]) == (
        environment, base_url, mcp,
    )


@pytest.mark.unit
@pytest.mark.parametrize("job", ["resolve-rollback", "rollback-prod"])
def test_rollback_requires_a_failed_verification(job):
    condition = _condition(job)
    assert "||" not in condition  # every clause is mandatory
    clauses = condition.split(" && ")
    assert {"always()", "needs.deploy-prod.result == 'success'", FAILED_GUARD} <= set(clauses)
    assert "skipped" not in condition and "passed" not in condition
    assert {"deploy-prod", "verify-prod"} <= set(JOBS[job]["needs"])


@pytest.mark.unit
def test_rollback_redeploys_the_resolved_release():
    rollback, deploy = JOBS["rollback-prod"], JOBS["deploy-prod"]
    assert "needs.resolve-rollback.result == 'success'" in _condition("rollback-prod")
    assert rollback["uses"] == "./.github/workflows/_deploy-ssh.yml"
    assert rollback["secrets"] == deploy["secrets"]
    for key in ("environment", "deploy_dir", "compose_file"):
        assert rollback["with"][key] == deploy["with"][key]
    for key, output in {
        "git_ref": "tag",
        "backend_image_digest": "backend-digest",
        "frontend_image_digest": "frontend-digest",
    }.items():
        assert rollback["with"][key] == f"${{{{ needs.resolve-rollback.outputs.{output} }}}}"


@pytest.mark.unit
def test_rolled_back_site_is_checked_again():
    job = JOBS["verify-rollback"]
    assert job["uses"] == VERIFY_WORKFLOW
    assert "needs.rollback-prod.result == 'success'" in _condition("verify-rollback")


# --- QA gate before production (#505) ---

GATE = "gate-qa-before-prod"
RELEASE = {"event_name": "release", "event": {"release": {"prerelease": False}}}
PRERELEASE = {"event_name": "release", "event": {"release": {"prerelease": True}}}
DISPATCH = {"event_name": "workflow_dispatch"}
PUSH = {"event_name": "push"}


def _evaluate(expression: str, needs: dict, github: dict, environment: str = "") -> bool:
    """Evaluate the small part of the GitHub expression syntax that deploy.yml uses."""
    context = {"needs": needs, "github": github, "inputs": {"environment": environment}}

    def value(match):
        node = context
        for key in match.group(0).split("."):
            node = node.get(key, "") if isinstance(node, dict) else ""
        return repr(node)

    python = re.sub(r"\b(?:needs|github|inputs)(?:\.[\w-]+)+", value, " ".join(expression.split()))
    for old, new in {
        "&&": " and ", "||": " or ", "always()": "True",
        "== true": "== True", "== false": "== False",
    }.items():
        python = python.replace(old, new)
    return bool(eval(python, {"__builtins__": {}}))  # noqa: S307 - our own workflow file


def _simulate(github: dict, environment: str = "", **finished) -> dict:
    """Walk deploy.yml and return each job's result.

    ``finished`` overrides how a job ends if it runs, as (result, overall_status).
    """
    done: dict[str, dict] = {}
    while len(done) < len(JOBS):
        ready = [
            name for name, job in JOBS.items()
            if name not in done and set(job.get("needs", [])) <= set(done)
        ]
        assert ready, "deploy.yml has a dependency cycle or an unknown job"
        for name in ready:
            needs = {dep: done[dep] for dep in JOBS[name].get("needs", [])}
            condition = JOBS[name].get("if", "")
            # Without always(), GitHub adds an implicit success().
            runs = "always()" in condition or all(
                need["result"] == "success" for need in needs.values()
            )
            if runs and condition:
                runs = _evaluate(condition, needs, github, environment)
            result, status = finished.get(name.replace("-", "_"), ("success", ""))
            done[name] = {
                "result": result if runs else "skipped",
                "outputs": {"overall_status": status} if runs else {},
            }
    return {name: job["result"] for name, job in done.items()}


@pytest.mark.unit
def test_gate_checks_qa_with_the_shared_workflow():
    gate = JOBS[GATE]
    assert gate["uses"] == VERIFY_WORKFLOW
    assert gate["secrets"] == "inherit"
    inputs = gate["with"]
    assert (inputs["environment"], inputs["base_url"], inputs["run_mcp_smoke"]) == (
        "qa", "https://qa.regression.shawnjsandy.com", "false",
    )


@pytest.mark.unit
def test_gate_runs_before_promotion_and_deploy():
    assert GATE in JOBS["promote-prod"]["needs"]
    assert "promote-prod" in JOBS["deploy-prod"]["needs"]
    assert not {"promote-prod", "deploy-prod"} & set(JOBS[GATE]["needs"])


@pytest.mark.unit
@pytest.mark.parametrize(
    ("github", "environment", "gated"),
    [
        (RELEASE, "", True),
        (DISPATCH, "production", True),
        (PRERELEASE, "", False),
        (DISPATCH, "qa", False),
        (PUSH, "", False),
    ],
)
def test_gate_runs_only_on_the_production_path(github, environment, gated):
    results = _simulate(github, environment, gate_qa_before_prod=("success", "passed"))
    expected = "success" if gated else "skipped"
    for job in (GATE, "promote-prod", "deploy-prod", "verify-prod"):
        assert results[job] == expected, job
    assert results["deploy-qa"] == ("skipped" if gated else "success")
    assert results["notify-failure"] == "skipped"


@pytest.mark.unit
@pytest.mark.parametrize(("github", "environment"), [(RELEASE, ""), (DISPATCH, "production")])
@pytest.mark.parametrize(
    ("gate", "promoted", "alerted"),
    [
        (("success", "passed"), True, False),
        (("success", "skipped"), True, False),
        (("success", "failed"), False, True),
        (("failure", ""), False, True),  # the checks could not be run
        (("success", ""), False, False),
        (("cancelled", ""), False, False),
    ],
)
def test_gate_result_decides_the_promotion(github, environment, gate, promoted, alerted):
    results = _simulate(github, environment, gate_qa_before_prod=gate)
    for job in ("promote-prod", "deploy-prod", "verify-prod"):
        assert results[job] == ("success" if promoted else "skipped"), job
    assert results["notify-failure"] == ("success" if alerted else "skipped")
    assert results["rollback-prod"] == "skipped"


@pytest.mark.unit
def test_failed_ci_stops_the_gate_and_the_promotion():
    results = _simulate(RELEASE, ci=("failure", ""), gate_qa_before_prod=("success", "passed"))
    assert {results[job] for job in (GATE, "promote-prod", "deploy-prod")} == {"skipped"}


@pytest.mark.unit
@pytest.mark.parametrize("gate_status", ["passed", "skipped"])
@pytest.mark.parametrize(
    ("verify", "rolled_back", "alerted"),
    [
        (("success", "passed"), False, False),
        (("success", "skipped"), False, False),
        (("success", "failed"), True, True),
        (("failure", ""), False, True),
    ],
)
def test_prod_verification_and_rollback_remain_the_backup(gate_status, verify, rolled_back, alerted):
    results = _simulate(
        RELEASE, gate_qa_before_prod=("success", gate_status), verify_prod=verify,
    )
    assert results["verify-prod"] == verify[0]
    for job in ("resolve-rollback", "rollback-prod", "verify-rollback"):
        assert results[job] == ("success" if rolled_back else "skipped"), job
    assert results["notify-failure"] == ("success" if alerted else "skipped")


@pytest.mark.unit
def test_promoting_without_signed_in_checks_is_flagged(tmp_path):
    step = JOBS["promote-prod"]["steps"][0]
    for status in ("passed", "skipped"):
        needs = {GATE: {"outputs": {"overall_status": status}}}
        assert _evaluate(step["if"], needs, RELEASE) == (status == "skipped")
    result, files = _run(tmp_path, step["run"], {})
    assert result.returncode == 0, result.stderr
    assert "::warning::" in result.stdout
    assert "without signed-in checks" in files["GITHUB_STEP_SUMMARY"]
    assert "`LIVE_SESSION_COOKIE`" in files["GITHUB_STEP_SUMMARY"]


# --- Overall status ---


@pytest.mark.unit
@pytest.mark.parametrize(
    ("changes", "overall", "exit_code"),
    [
        ({}, "passed", 0),
        ({"PUBLIC_OUTCOME": "failure"}, "failed", 0),
        ({"MCP_OUTCOME": "failure", "MCP_REPORTED": "failed"}, "failed", 0),
        ({"MCP_OUTCOME": "failure", "MCP_REPORTED": ""}, "failed", 0),  # it crashed
        ({"PLAYWRIGHT_OUTCOME": "failure"}, "failed", 0),
        ({"PLAYWRIGHT_OUTCOME": "failure", "PLAYWRIGHT_SIGNED_IN": ""}, "failed", 0),
        # No credentials at all.
        ({"MCP_REPORTED": "skipped", "PLAYWRIGHT_SIGNED_IN": ""}, "skipped", 0),
        # QA: MCP is off.
        ({"MCP_OUTCOME": "skipped", "MCP_REPORTED": "", "PLAYWRIGHT_SIGNED_IN": ""}, "skipped", 0),
        ({"MCP_OUTCOME": "skipped", "MCP_REPORTED": ""}, "passed", 0),
        # One signed-in suite ran, or the Playwright suite isn't merged yet.
        ({"PLAYWRIGHT_SIGNED_IN": ""}, "passed", 0),
        ({"NODE_OUTCOME": "skipped", "INSTALL_OUTCOME": "skipped",
          "PLAYWRIGHT_OUTCOME": "skipped", "PLAYWRIGHT_SIGNED_IN": ""}, "passed", 0),
        # Broken tooling says nothing about the release, unless a check failed too.
        ({"INSTALL_OUTCOME": "failure", "PLAYWRIGHT_OUTCOME": "skipped"}, "", 1),
        ({"INSTALL_OUTCOME": "failure", "PLAYWRIGHT_OUTCOME": "skipped",
          "PUBLIC_OUTCOME": "failure"}, "failed", 0),
    ],
)
def test_overall_status(tmp_path, changes, overall, exit_code):
    env = {
        "ENVIRONMENT": "production", "BASE_URL": "https://x.test", "DEPLOYED_REF": "v1",
        "PUBLIC_OUTCOME": "success", "CHECKOUT_OUTCOME": "success",
        "MCP_OUTCOME": "success", "MCP_REPORTED": "passed",
        "NODE_OUTCOME": "success", "INSTALL_OUTCOME": "success",
        "PLAYWRIGHT_OUTCOME": "success", "PLAYWRIGHT_SIGNED_IN": "true",
        **changes,
    }
    script = _script(VERIFY["jobs"]["verify"]["steps"], "Work out the overall status")
    result, files = _run(tmp_path, script, env)
    assert result.returncode == exit_code, result.stderr
    outputs = _outputs(files["GITHUB_OUTPUT"])
    assert outputs["overall_status"] == overall
    assert {outputs["mcp_status"], outputs["playwright_status"]} <= {"passed", "skipped", "failed"}


@pytest.mark.unit
def test_every_check_reports_through_the_status_step():
    steps = {step.get("id"): step for step in VERIFY["jobs"]["verify"]["steps"]}
    for step_id in ("public", "checkout", "mcp", "node", "install", "playwright"):
        assert steps[step_id]["continue-on-error"] == "true"
        assert f"steps.{step_id}.outcome" in str(steps["overall"]["env"])


@pytest.mark.unit
@pytest.mark.parametrize(
    ("mcp", "signin_code", "mcp_code", "exit_code"),
    [
        ("true", 200, 401, 0),
        ("true", 200, 200, 1),
        ("true", 502, 401, 1),
        ("false", 200, 404, 0),
    ],
)
def test_public_checks(tmp_path, mcp, signin_code, mcp_code, exit_code):
    curl = f'case "$*" in *x.test/mcp*) printf {mcp_code};; *) printf {signin_code};; esac'
    script = _script(VERIFY["jobs"]["verify"]["steps"], "Public checks (no sign-in)")
    env = {"BASE_URL": "https://x.test/", "RUN_MCP_SMOKE": mcp, "ATTEMPTS": "2", "RETRY_SECONDS": "0"}
    result, _ = _run(tmp_path, script, env, {"curl": curl})
    assert result.returncode == exit_code, result.stdout
    assert ("POST /mcp" in result.stdout) == (mcp == "true")


# --- Which release to roll back to ---


def _resolve(tmp_path, failed: str, good_runs: set[str], event: str = "release"):
    releases = [
        {"tag_name": tag, "draft": draft, "prerelease": pre, "published_at": published}
        for tag, draft, pre, published in [
            ("v1.4.0", True, False, None),
            ("v1.3.0", False, False, "2026-01-05T00:00:00Z"),
            ("v1.3.0-rc1", False, True, "2026-01-04T00:00:00Z"),
            ("v1.2.0", False, False, "2026-01-03T00:00:00Z"),
            ("v1.1.0", False, False, "2026-01-02T00:00:00Z"),
        ]
    ]
    (tmp_path / "all.json").write_text(json.dumps(releases))
    good = " ".join(good_runs)
    gh = f"""
case "$*" in
  *releases?per_page*) cat all.json ;;
  *deploy.yml/runs*)
    for tag in {good}; do case "$*" in *"branch=$tag "*) echo 1; exit;; esac; done; echo 0 ;;
  *git/ref/tags/*) ;;
  *) echo "unexpected: $*" >&2; exit 9 ;;
esac"""
    script = _script(JOBS["resolve-rollback"]["steps"], "Find the last known-good release")
    env = {"REPO": "o/r", "FAILED_TAG": failed, "EVENT_NAME": event}
    result, files = _run(tmp_path, script, env, {"gh": gh})
    return result, _outputs(files["GITHUB_OUTPUT"]).get("tag")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("failed", "good_runs", "event", "expected"),
    [
        ("v1.3.0", {"v1.2.0", "v1.1.0"}, "release", "v1.2.0"),
        # v1.2.0 failed too: don't go back to it. Nor to the RC.
        ("v1.3.0", {"v1.3.0-rc1", "v1.1.0"}, "release", "v1.1.0"),
        # Never the failed release itself, even if an earlier run of it was green.
        ("v1.3.0", {"v1.3.0", "v1.2.0"}, "release", "v1.2.0"),
        # A manual deploy of an older tag goes back, not forward.
        ("v1.2.0", {"v1.3.0", "v1.1.0"}, "workflow_dispatch", "v1.1.0"),
    ],
)
def test_rollback_target(tmp_path, failed, good_runs, event, expected):
    result, tag = _resolve(tmp_path, failed, good_runs, event)
    assert result.returncode == 0, result.stdout + result.stderr
    assert tag == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    ("failed", "good_runs", "message"),
    [
        ("v1.3.0", set(), "No known-good release"),
        ("v1.2.0", {"v1.1.0"}, "Not rolling back over a newer release"),
    ],
)
def test_no_safe_rollback_target(tmp_path, failed, good_runs, message):
    result, tag = _resolve(tmp_path, failed, good_runs)
    assert result.returncode == 1
    assert message in result.stdout
    assert tag is None


# --- Alerts ---

NOTIFY_STEPS = JOBS["notify-failure"]["steps"]


@pytest.mark.unit
def test_notify_runs_on_either_failure_and_leaves_the_run_red():
    condition = _condition("notify-failure")
    assert condition.startswith("always() && (")
    for job in ("verify-qa", "verify-prod"):
        assert f"needs.{job}.outputs.overall_status == 'failed'" in condition
    assert "rollback-prod" in JOBS["notify-failure"]["needs"]
    assert JOBS["notify-failure"]["permissions"] == {"issues": "write"}
    # promote-prod and resolve-rollback both look for successful runs.
    assert NOTIFY_STEPS[-1]["if"] == "always()"
    assert NOTIFY_STEPS[-1]["run"].rstrip().endswith("exit 1")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({}, "rolled back to v1.2.0, all checks pass"),
        ({"RECHECK": "failed"}, "STILL FAIL"),
        ({"ROLLBACK_RESULT": "failure"}, "did not complete"),
        ({"RESOLVE_RESULT": "failure", "ROLLBACK_RESULT": "skipped"}, "NOT ROLLED BACK"),
        ({"OVERALL": "", "RESOLVE_RESULT": "skipped", "ROLLBACK_RESULT": "skipped"}, "not attempted"),
        ({"ENVIRONMENT": "qa"}, "QA is never rolled back"),
    ],
)
def test_alert_text(tmp_path, changes, expected):
    env = {
        "ENVIRONMENT": "production", "REF": "v1.3.0", "RUN_URL": "https://run.test/1",
        "OVERALL": "failed", "MCP": "failed", "PLAYWRIGHT": "skipped",
        "RESOLVE_RESULT": "success", "ROLLBACK_RESULT": "success",
        "ROLLBACK_TAG": "v1.2.0", "RECHECK": "passed", **changes,
    }
    result, files = _run(tmp_path, _script(NOTIFY_STEPS, "Write the alert"), env)
    assert result.returncode == 0, result.stderr
    text = files["GITHUB_ENV"]
    rollback = re.search(r"^- Rollback: (.*)$", text, re.M).group(1)
    assert expected in rollback
    for part in (env["ENVIRONMENT"], "v1.3.0", "https://run.test/1"):
        assert part in text


@pytest.mark.unit
@pytest.mark.parametrize(
    ("gate_overall", "verification"),
    [
        ("failed", "failed (MCP: skipped, Playwright: failed)"),
        ("", "could not run (MCP: skipped, Playwright: failed)"),
    ],
)
def test_alert_text_when_the_gate_blocks_a_promotion(tmp_path, gate_overall, verification):
    env = {
        "ENVIRONMENT": "qa", "REF": "v1.3.0", "RUN_URL": "https://run.test/1",
        "OVERALL": "", "MCP": "", "PLAYWRIGHT": "",
        "RESOLVE_RESULT": "skipped", "ROLLBACK_RESULT": "skipped", "ROLLBACK_TAG": "", "RECHECK": "",
        "GATE_BLOCKED": "true", "GATE_OVERALL": gate_overall,
        "GATE_MCP": "skipped", "GATE_PLAYWRIGHT": "failed",
    }
    result, files = _run(tmp_path, _script(NOTIFY_STEPS, "Write the alert"), env)
    assert result.returncode == 0, result.stderr
    text = files["GITHUB_ENV"]
    assert "ALERT_TITLE=Production promotion blocked by QA checks\n" in text
    assert "- Blocked ref: v1.3.0\n" in text
    assert f"- Verification: {verification}\n" in text
    assert "nothing was promoted or deployed to production" in text


@pytest.mark.unit
@pytest.mark.parametrize(
    ("result", "status", "blocked"),
    [
        ("success", "failed", True),
        ("failure", "", True),
        ("success", "passed", False),
        ("success", "skipped", False),
        ("skipped", "", False),
    ],
)
def test_alert_knows_when_the_gate_blocked(result, status, blocked):
    env = next(step["env"] for step in NOTIFY_STEPS if step["name"] == "Write the alert")
    expression = env["GATE_BLOCKED"].removeprefix("${{").removesuffix("}}")
    needs = {GATE: {"result": result, "outputs": {"overall_status": status}}}
    assert _evaluate(expression, needs, RELEASE) == blocked


@pytest.mark.unit
@pytest.mark.parametrize(
    ("webhook", "curl_exit", "called"),
    [("", 0, False), ("https://hook.test/x", 0, True), ("https://hook.test/x", 22, True)],
)
def test_slack_never_fails_the_job(tmp_path, webhook, curl_exit, called):
    env = {"SLACK_WEBHOOK_URL": webhook, "ALERT_TITLE": 'A "title"', "ALERT_BODY": "- one\n- two"}
    curl = f'cat > "$LOG"; exit {curl_exit}'
    result, _ = _run(tmp_path, _script(NOTIFY_STEPS, "Post to Slack"), env, {"curl": curl})
    assert result.returncode == 0, result.stderr
    log = tmp_path / "log"
    assert log.exists() == called
    if called:
        text = json.loads(log.read_text())["text"]
        assert 'A "title"' in text and text.endswith("- one\n- two")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("open_issues", "expected"),
    [
        ([], "issue create"),
        ([{"number": 7, "title": "Alert: production"}], "issue comment 7"),
        ([{"number": 8, "title": "Alert: qa"}], "issue create"),
    ],
)
def test_github_issue_is_opened_or_commented_on(tmp_path, open_issues, expected):
    (tmp_path / "issues.json").write_text(json.dumps(open_issues))
    gh = 'echo "$*" >> "$LOG"; if [ "$1 $2" = "issue list" ]; then cat issues.json; fi'
    env = {"ALERT_TITLE": "Alert: production", "ALERT_BODY": "details", "OWNER": "owner"}
    script = _script(NOTIFY_STEPS, "Open or update the alert issue")
    result, _ = _run(tmp_path, script, env, {"gh": gh})
    assert result.returncode == 0, result.stderr
    last_call = (tmp_path / "log").read_text().splitlines()[-1]
    assert last_call.startswith(expected) and "details" in last_call
    if expected == "issue create":
        assert "--label post-deploy-alert" in last_call
