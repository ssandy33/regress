"""Static-config tests for Docker disk reclaim in ``_deploy-ssh.yml``.

QA and prod share one box. When ``/`` filled up, deploys died on ``git reset
--hard`` before reaching the prune at the end of the script, so the reclaim has
to run before anything that writes to disk, and must never touch volumes.

Same pattern as ``test_deploy_pull_config.py``: no app, DB or network. Comment
lines are dropped so that prose mentioning a command can't satisfy a check.
"""

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
DEPLOY_SSH_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "_deploy-ssh.yml"

THRESHOLD_CHECK = 'if [ -n "$PRE_USED_PCT" ] && [ "$PRE_USED_PCT" -ge 85 ]; then'
RECLAIM_COMMANDS = [
    "docker container prune -f || true",
    "docker image prune -af || true",
    "docker builder prune -af || true",
]
DISK_WRITING_COMMANDS = [
    "docker login ghcr.io",
    "git fetch origin",
    "git reset --hard",
    "docker compose -f ${{ inputs.compose_file }} pull",
]
ROUTINE_PRUNE = 'docker image prune -af --filter "until=24h" || true'


@pytest.fixture
def remote_lines() -> list[str]:
    """Commands of the script run on the box: stripped, without comments."""
    config = yaml.safe_load(DEPLOY_SSH_WORKFLOW.read_text())
    step = next(
        s for s in config["jobs"]["deploy"]["steps"] if s.get("name") == "Deploy via SSH"
    )
    # "2>&1" skips the comment above the ssh call that also quotes the marker.
    _, _, after_marker = step["with"]["command"].partition("2>&1 <<'ENDSSH'")
    _, _, body = after_marker.partition("\n")
    script, end_marker, _ = body.partition("\nENDSSH\n")
    assert end_marker, "heredoc terminator must sit at column 0 after YAML parsing"
    lines = [line.strip() for line in script.splitlines()]
    return [line for line in lines if line and not line.startswith("#")]


def _first_index(lines: list[str], command: str) -> int:
    """Index of the first line containing ``command``; fails if there is none."""
    index = next((i for i, line in enumerate(lines) if command in line), None)
    assert index is not None, f"missing from the deploy script: {command}"
    return index


@pytest.mark.unit
def test_workflow_is_valid_yaml() -> None:
    """The workflow parses and still defines the deploy job."""
    config = yaml.safe_load(DEPLOY_SSH_WORKFLOW.read_text())
    assert "deploy" in config["jobs"]


@pytest.mark.unit
def test_disk_check_is_first_after_set_e(remote_lines: list[str]) -> None:
    """Usage is reported and measured before any other work."""
    assert remote_lines[:5] == [
        "set -e",
        "df -h /",
        "docker system df || true",
        """PRE_USED_PCT=$(df -P / | awk 'NR==2 {gsub(/%/,"",$5); print $5}')""",
        THRESHOLD_CHECK,
    ]


@pytest.mark.unit
def test_reclaim_is_gated_and_reports_result(remote_lines: list[str]) -> None:
    """The full prunes run only inside the 85% check, then usage is re-logged."""
    start = remote_lines.index(THRESHOLD_CHECK)
    block = remote_lines[start + 1 : remote_lines.index("fi", start)]
    assert [line for line in block if " prune " in line] == RECLAIM_COMMANDS
    assert block[-2:] == ["df -h /", "docker system df || true"]
    for command in RECLAIM_COMMANDS:
        assert remote_lines.count(command) == 1, f"{command} must only run when gated"


@pytest.mark.unit
@pytest.mark.parametrize("later", DISK_WRITING_COMMANDS)
@pytest.mark.parametrize("reclaim", RECLAIM_COMMANDS)
def test_reclaim_precedes_disk_writes(
    remote_lines: list[str], reclaim: str, later: str
) -> None:
    """Each reclaim command runs before each step that needs free disk."""
    assert _first_index(remote_lines, reclaim) < _first_index(remote_lines, later)


@pytest.mark.unit
def test_routine_prunes_run_at_end_of_deploy(remote_lines: list[str]) -> None:
    """The 24h unused-image prune joins, and doesn't replace, the older prunes."""
    dangling = remote_lines.index("docker image prune -f")
    assert remote_lines[dangling + 1 : dangling + 3] == [
        ROUTINE_PRUNE,
        "docker builder prune -f --filter until=168h",
    ]
    assert _first_index(remote_lines, "up -d --force-recreate") < dangling


@pytest.mark.unit
def test_never_prunes_volumes() -> None:
    """Volumes hold the SQLite DBs, so no prune may reach them."""
    text = DEPLOY_SSH_WORKFLOW.read_text()
    assert "docker volume prune" not in text
    assert "docker system prune" not in text
    assert "--volumes" not in text
