#!/bin/bash
# Save the Alpha Vantage key into this stack's .env (issue #491). Works like
# save-mcp-env.sh: every other line is kept, and without a key nothing changes,
# so a value set by hand on the box survives.
set -euo pipefail

if [ -z "${ALPHA_VANTAGE_API_KEY:-}" ]; then
  echo "Alpha Vantage key: not supplied by the deploy, leaving .env as it is."
  exit 0
fi

umask 077
touch .env
TMP=$(mktemp)
trap 'rm -f "$TMP"' EXIT
{
  awk '!/^ALPHA_VANTAGE_API_KEY=/' .env
  echo "ALPHA_VANTAGE_API_KEY=${ALPHA_VANTAGE_API_KEY}"
} > "$TMP"
cat "$TMP" > .env
echo "Alpha Vantage key: saved to .env."
