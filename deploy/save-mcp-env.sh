#!/bin/bash
# Save the Claude connector's GitHub OAuth App values into this stack's .env
# (issue #480), so nobody has to log in to the box to set them. Run by
# .github/workflows/_deploy-ssh.yml from the stack's directory, before
# `docker compose up`. Every other line of .env is kept. With either value
# missing it changes nothing, so values set by hand on the box survive.
set -euo pipefail

if [ -z "${MCP_GITHUB_CLIENT_ID:-}" ] || [ -z "${MCP_GITHUB_CLIENT_SECRET:-}" ]; then
  echo "MCP settings: not supplied by the deploy, leaving .env as it is."
  exit 0
fi

umask 077
touch .env
TMP=$(mktemp)
trap 'rm -f "$TMP"' EXIT
{
  # awk, not grep -v: it succeeds on an empty file and always ends the last line.
  awk '!/^MCP_GITHUB_CLIENT_(ID|SECRET)=/' .env
  echo "MCP_GITHUB_CLIENT_ID=${MCP_GITHUB_CLIENT_ID}"
  echo "MCP_GITHUB_CLIENT_SECRET=${MCP_GITHUB_CLIENT_SECRET}"
} > "$TMP"
# Write into the existing file so its owner and permissions stay the same.
cat "$TMP" > .env
echo "MCP settings: saved to .env."
