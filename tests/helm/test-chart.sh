#!/usr/bin/env bash
# Render charts/indico-mcp with helm and check the manifests it produces.
# Run through pixi: `pixi run -e helm helm-test`.
set -euo pipefail

CHART="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../charts/indico-mcp" && pwd)"
# The release tbump keeps Chart.yaml's appVersion and values.yaml's pin at.
APP_VERSION="$(sed -n 's/^appVersion: "\(.*\)"$/\1/p' "${CHART}/Chart.yaml")"
failures=0

render() {
  # Release name indico-mcp, as at the AF: fullname collapses to indico-mcp.
  helm template indico-mcp "${CHART}" "$@"
}

pass() { echo "ok   - $1"; }
fail() {
  echo "FAIL - $1"
  failures=$((failures + 1))
}

# expect_contains <description> <needle> <helm template args...>
expect_contains() {
  local desc="$1" needle="$2" output
  shift 2
  if ! output="$(render "$@")"; then
    fail "${desc} (render failed)"
  elif grep -qF -- "${needle}" <<<"${output}"; then pass "${desc}"; else fail "${desc}"; fi
}

# expect_absent <description> <needle> <helm template args...>
expect_absent() {
  local desc="$1" needle="$2" output
  shift 2
  if ! output="$(render "$@")"; then
    fail "${desc} (render failed)"
  elif grep -qF -- "${needle}" <<<"${output}"; then fail "${desc}"; else pass "${desc}"; fi
}

# expect_render_error <description> <message> <helm template args...>
expect_render_error() {
  local desc="$1" message="$2" output
  shift 2
  if output="$(render "$@" 2>&1)"; then
    fail "${desc} (rendered without error)"
  elif grep -qF -- "${message}" <<<"${output}"; then
    pass "${desc}"
  else
    fail "${desc} (unexpected error: ${output})"
  fi
}

SERVICE=(--show-only templates/service.yaml)
DEPLOYMENT=(--show-only templates/deployment.yaml)
CONFIGMAP=(--show-only templates/configmap.yaml)

# The server and its arguments.
expect_contains "serves over HTTP on port 8000" \
  "exec indico-mcp '--transport' 'http' '--host' '0.0.0.0' '--port' '8000'" "${DEPLOYMENT[@]}"
expect_contains "readOnly (the default) adds --read-only" "'--read-only'" "${DEPLOYMENT[@]}"
expect_absent "readOnly=false drops --read-only" "--read-only" "${DEPLOYMENT[@]}" --set readOnly=false
expect_absent "no --auth-cache-ttl unless set" "--auth-cache-ttl" "${DEPLOYMENT[@]}"
expect_contains "server.authCacheTtl adds --auth-cache-ttl" "'--auth-cache-ttl' '30'" \
  "${DEPLOYMENT[@]}" --set server.authCacheTtl=30
expect_contains "extraArgs are appended, quoted" "'--read-only' '--some flag'" \
  "${DEPLOYMENT[@]}" --set 'extraArgs={--some flag}'
expect_contains "indico.baseUrl defaults to indico.cern.ch" 'value: "https://indico.cern.ch"' "${DEPLOYMENT[@]}"
expect_contains "indico.baseUrl sets INDICO_BASE_URL" 'value: "https://indico.example.org"' \
  "${DEPLOYMENT[@]}" --set indico.baseUrl=https://indico.example.org
expect_contains "probes hit /healthz on the http port" "path: /healthz" "${DEPLOYMENT[@]}"
expect_contains "extraEnv is rendered" "name: FOO" "${DEPLOYMENT[@]}" \
  --set 'extraEnv[0].name=FOO' --set 'extraEnv[0].value=bar'

# No shared Indico token, ever: HTTP mode authenticates each caller with
# their own token, and the server refuses to start with one in its env.
expect_absent "no INDICO_TOKEN is rendered by default" "INDICO_TOKEN" --set ingress.enabled=true \
  --set ingress.host=indico-mcp.example.com
expect_absent "no Secret is rendered" "kind: Secret"
expect_render_error "extraEnv INDICO_TOKEN is refused" "shared Indico token" \
  --set 'extraEnv[0].name=INDICO_TOKEN' --set 'extraEnv[0].value=x'
expect_render_error "extraEnv INDICO_<NAME>_TOKEN is refused" "shared Indico token" \
  --set 'extraEnv[0].name=INDICO_CERN_TOKEN' --set 'extraEnv[0].value=x'

# pixi + conda-forge runtime.
expect_contains "pixi.toml pins the chart's appVersion (${APP_VERSION})" "indico-mcp = \"==${APP_VERSION}\"" \
  "${CONFIGMAP[@]}"
expect_contains "indicoMcp.version overrides the pin" 'indico-mcp = "==1.2.3"' \
  "${CONFIGMAP[@]}" --set indicoMcp.version=1.2.3
expect_contains "pixiLockContent is mounted" "pixi.lock: |" "${CONFIGMAP[@]}" \
  --set indicoMcp.pixiLockContent=lock

# Service and labels: what flux_apps' NetworkPolicy and the AF gateway's
# http://indico-mcp.mcp.svc.cluster.local:80/mcp expect.
expect_contains "service is named after the release" "name: indico-mcp" "${SERVICE[@]}"
expect_contains "service listens on port 80" "port: 80" "${SERVICE[@]}"
expect_contains "service targets the http port" "targetPort: http" "${SERVICE[@]}"
expect_contains "selector has app.kubernetes.io/name" "app.kubernetes.io/name: indico-mcp" "${SERVICE[@]}"
expect_contains "selector has app.kubernetes.io/instance" "app.kubernetes.io/instance: indico-mcp" "${SERVICE[@]}"

# Optional ingress, off by default; no NetworkPolicy in the chart.
expect_absent "no Ingress by default" "kind: Ingress"
expect_contains "ingress.enabled renders an Ingress" "kind: Ingress" \
  --set ingress.enabled=true --set ingress.host=indico-mcp.example.com
expect_render_error "ingress.enabled requires ingress.host" "requires ingress.host" --set ingress.enabled=true
expect_absent "no NetworkPolicy" "kind: NetworkPolicy"

if ((failures > 0)); then
  echo "${failures} check(s) failed"
  exit 1
fi
echo "all checks passed"
