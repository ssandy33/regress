"""Prod routing and env wiring for the MCP server (issue #480)."""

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
