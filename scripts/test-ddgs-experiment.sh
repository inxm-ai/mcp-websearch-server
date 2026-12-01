#!/usr/bin/env bash
# The QA-only DDGS experiment (searxng.ddgs). Off, the chart renders nothing
# of DDGS; on, DDGS is a localhost-only sidecar in the SearXNG pod and an
# engine only a query naming it reaches.
set -euo pipefail

CHART_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../infra/helm" && pwd)"
SEARXNG_NAME="ext-mcp-websearch-server-searxng"
DDGS_ENGINE="ddgs text"

render() {
  helm template mcp-websearch-server "${CHART_DIR}" "$@"
}
settings() {
  yq -r "select(.kind == \"ConfigMap\" and .metadata.name == \"${SEARXNG_NAME}\") | .data[\"settings.yml\"]"
}
searxng_pod() {
  yq "select(.kind == \"Deployment\" and .metadata.name == \"${SEARXNG_NAME}\") | .spec.template.spec"
}

# Off (the default): no trace of DDGS anywhere in the chart.
off="$(render)"
if grep -qi 'ddgs' <<<"${off}"; then
  echo "expected no DDGS in the default render" >&2
  exit 1
fi
test "$(searxng_pod <<<"${off}" | yq '.containers | length')" = "1"

on="$(render --set searxng.ddgs.enabled=true)"
pod="$(searxng_pod <<<"${on}")"
ddgs="$(yq '.containers[] | select(.name == "ddgs")' <<<"${pod}")"

# One sidecar, bound to 127.0.0.1, exposing no port, without probes (its
# failure must never take the pod out of the Service).
test "$(yq '.containers | length' <<<"${pod}")" = "2"
grep -q -- '--host 127.0.0.1' <<<"$(yq -r '.args[0]' <<<"${ddgs}")"
test "$(yq '.ports // [] | length' <<<"${ddgs}")" = "0"
test "$(yq '.readinessProbe // "none"' <<<"${ddgs}")" = "none"
test "$(yq '.livenessProbe // "none"' <<<"${ddgs}")" = "none"
# Installs exactly the hash-locked release.
grep -q -- '--require-hashes' <<<"$(yq -r '.args[0]' <<<"${ddgs}")"
grep -qx 'ddgs==9.16.1 \\' <<<"$(yq -r "select(.kind == \"ConfigMap\") | .data[\"ddgs-requirements.txt\"] // \"\"" <<<"${on}")"
# No Service port or other Service reaches it.
test "$(yq -r 'select(.kind == "Service") | .spec.ports[].port' <<<"${on}" | sed '/^---$/d' | sort -u | paste -sd, -)" \
  = "$(yq -r 'select(.kind == "Service") | .spec.ports[].port' <<<"${off}" | sed '/^---$/d' | sort -u | paste -sd, -)"

# The engine: disabled and outside every category the MCP server queries
# (general, news), so only engines=ddgs text selects it.
engine="$(settings <<<"${on}" | yq ".engines[] | select(.name == \"${DDGS_ENGINE}\")")"
test "$(yq '.disabled' <<<"${engine}")" = "true"
test "$(yq -r '.categories | join(",")' <<<"${engine}")" = "ddgs"
test "$(yq -r '.engine' <<<"${engine}")" = "json_engine"
grep -q '^http://127.0.0.1:4479/' <<<"$(yq -r '.search_url' <<<"${engine}")"
test "$(settings <<<"${on}" | yq '[.engines[] | select(.engine == "json_engine")] | length')" = "1"
# The baseline engines are unchanged.
test "$(settings <<<"${on}" | yq -r '.use_default_settings.engines.keep_only | join(",")')" \
  = "$(settings <<<"${off}" | yq -r '.use_default_settings.engines.keep_only | join(",")')"

echo "mcp-websearch-server DDGS experiment checks passed"
