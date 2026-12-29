"""Prod routing and env wiring for the MCP server (issue #480)."""

import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.unit
def test_prod_caddy_routes_mcp_to_backend():
    prod_block = (ROOT / "deploy" / "Caddyfile").read_text().split("\nqa.{$DOMAIN}")[0]
    matcher = next(
        line for line in prod_block.splitlines() if line.strip().startswith("@mcp path")
    )
    assert set(matcher.split()[2:]) == {
        "/mcp",
        "/oauth/*",
        "/.well-known/oauth-protected-resource",
        "/.well-known/oauth-protected-resource/*",
        "/.well-known/oauth-authorization-server",
    }
    handler = prod_block.split("handle @mcp {")[1].split("\n\t}")[0]
    assert "reverse_proxy backend:8000" in handler


@pytest.mark.unit
def test_prod_compose_passes_mcp_settings_to_backend_only():
    services = yaml.safe_load((ROOT / "docker-compose.prod.yml").read_text())["services"]
    backend = "\n".join(services["backend"]["environment"])
    for name in ("MCP_PUBLIC_URL", "MCP_GITHUB_CLIENT_ID", "MCP_GITHUB_CLIENT_SECRET"):
        assert f"{name}=" in backend
    assert "MCP_GITHUB" not in "\n".join(services["frontend"]["environment"])


def _save_env(tmp_path, before: str | None, **values) -> str:
    env_file = tmp_path / ".env"
    if before is not None:
        env_file.write_text(before)
    result = subprocess.run(
        ["bash", str(ROOT / "deploy" / "save-mcp-env.sh")],
        cwd=tmp_path, env={"PATH": "/usr/bin:/bin", **values},
        capture_output=True, text=True, check=True,
    )
    assert "s3cret" not in result.stdout + result.stderr
    return env_file.read_text() if env_file.exists() else ""


@pytest.mark.unit
def test_save_mcp_env_keeps_other_settings_and_replaces_old_values(tmp_path):
    new = {"MCP_GITHUB_CLIENT_ID": "new-id", "MCP_GITHUB_CLIENT_SECRET": "s3cret"}
    before = "DOMAIN=x.test\nMCP_GITHUB_CLIENT_ID=old\n# note\nA='b $c'"  # no final newline
    after = _save_env(tmp_path, before, **new)
    lines = after.splitlines()
    assert [line for line in lines if not line.startswith("MCP_") and line] == [
        "DOMAIN=x.test", "# note", "A='b $c'",
    ]
    assert lines[-2:] == ["MCP_GITHUB_CLIENT_ID=new-id", "MCP_GITHUB_CLIENT_SECRET=s3cret"]
    assert _save_env(tmp_path, None, **new) == after  # running again changes nothing


@pytest.mark.unit
@pytest.mark.parametrize("values", [{}, {"MCP_GITHUB_CLIENT_ID": "only-id"}])
def test_save_mcp_env_without_both_values_changes_nothing(tmp_path, values):
    before = "MCP_GITHUB_CLIENT_ID=by-hand\nMCP_GITHUB_CLIENT_SECRET=by-hand\n"
    assert _save_env(tmp_path, before, **values) == before


@pytest.mark.unit
def test_only_the_prod_deploy_gets_the_mcp_secrets():
    workflows = ROOT / ".github" / "workflows"
    jobs = yaml.safe_load((workflows / "deploy.yml").read_text())["jobs"]
    names = {"MCP_GITHUB_CLIENT_ID", "MCP_GITHUB_CLIENT_SECRET"}
    assert names <= set(jobs["deploy-prod"]["secrets"])
    assert not names & set(jobs["deploy-qa"]["secrets"])
    script = (workflows / "_deploy-ssh.yml").read_text()
    assert script.index("bash deploy/save-mcp-env.sh </dev/null") < script.index("up -d --force")


def _save_earnings_key(tmp_path, before: str, **values) -> str:
    env_file = tmp_path / ".env"
    env_file.write_text(before)
    result = subprocess.run(
        ["bash", str(ROOT / "deploy" / "save-earnings-key.sh")],
        cwd=tmp_path, env={"PATH": "/usr/bin:/bin", **values},
        capture_output=True, text=True, check=True,
    )
    assert "k3y" not in result.stdout + result.stderr
    return env_file.read_text()


@pytest.mark.unit
def test_save_earnings_key_replaces_only_its_own_line(tmp_path):
    before = "DOMAIN=x.test\nALPHA_VANTAGE_API_KEY=\nMCP_GITHUB_CLIENT_ID=id"
    after = "DOMAIN=x.test\nMCP_GITHUB_CLIENT_ID=id\nALPHA_VANTAGE_API_KEY=k3y\n"
    assert _save_earnings_key(tmp_path, before, ALPHA_VANTAGE_API_KEY="k3y") == after
    assert _save_earnings_key(tmp_path, after) == after  # no key supplied


@pytest.mark.unit
def test_prod_backend_gets_the_earnings_key():
    backend = yaml.safe_load((ROOT / "docker-compose.prod.yml").read_text())["services"]["backend"]
    assert "ALPHA_VANTAGE_API_KEY=${ALPHA_VANTAGE_API_KEY:-}" in backend["environment"]
    workflows = ROOT / ".github" / "workflows"
    jobs = yaml.safe_load((workflows / "deploy.yml").read_text())["jobs"]
    assert "ALPHA_VANTAGE_API_KEY" in jobs["deploy-prod"]["secrets"]
    script = (workflows / "_deploy-ssh.yml").read_text()
    assert script.index("bash deploy/save-earnings-key.sh </dev/null") < script.index(
        "up -d --force"
    )
