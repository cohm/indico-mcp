#!/usr/bin/env bash
# Render charts/indico-mcp with helm and check the manifests it produces.
# Run through pixi: `pixi run -e helm helm-test`.
set -euo pipefail

CHART="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../charts/indico-mcp" && pwd)"
# The release tbump keeps Chart.yaml's appVersion and values.yaml's pin at.
APP_VERSION="$(sed -n 's/^appVersion: "\(.*\)"$/\1/p' "${CHART}/Chart.yaml")"
failures=0

render() {
  # Release name indico-mcp, so fullname collapses to indico-mcp.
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

# expect_line <description> <whole line> <helm template args...>
expect_line() {
  local desc="$1" line="$2" output
  shift 2
  if ! output="$(render "$@")"; then
    fail "${desc} (render failed)"
  elif grep -qxF -- "${line}" <<<"${output}"; then pass "${desc}"; else fail "${desc}"; fi
}

# expect_match <description> <extended regex for a whole line> <helm template args...>
expect_match() {
  local desc="$1" pattern="$2" output
  shift 2
  if ! output="$(render "$@")"; then
    fail "${desc} (render failed)"
  elif grep -qxE -- "${pattern}" <<<"${output}"; then pass "${desc}"; else fail "${desc}"; fi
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
SERVICE_ACCOUNT=(--show-only templates/serviceaccount.yaml)
INGRESS=(--show-only templates/ingress.yaml --set ingress.enabled=true --set ingress.host=indico-mcp.example.com)
TEST_POD=(--show-only templates/tests/test-healthz.yaml)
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
expect_absent "a null server.authCacheTtl adds no flag" "--auth-cache-ttl" "${DEPLOYMENT[@]}" \
  --set server.authCacheTtl=null
expect_absent "an empty server.authCacheTtl adds no flag" "--auth-cache-ttl" "${DEPLOYMENT[@]}" \
  --set-string server.authCacheTtl=
expect_contains "server.authCacheTtl=0 is kept" "'--auth-cache-ttl' '0'" \
  "${DEPLOYMENT[@]}" --set server.authCacheTtl=0
expect_render_error "a non-numeric server.authCacheTtl is refused" "server.authCacheTtl must be" \
  --set server.authCacheTtl=soon
expect_render_error "a negative server.authCacheTtl is refused" "server.authCacheTtl must be" \
  --set server.authCacheTtl=-5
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
expect_render_error "extraEnv token for a hyphenated instance name is refused" "shared Indico token" \
  --set 'extraEnv[0].name=INDICO_MY-SITE_TOKEN' --set 'extraEnv[0].value=x'
expect_render_error "extraEnv token for a lowercase instance name is refused" "shared Indico token" \
  --set 'extraEnv[0].name=INDICO_cern_TOKEN' --set 'extraEnv[0].value=x'
expect_contains "other INDICO_ variables are allowed" "name: INDICO_ROOMS_CACHE_DIR" "${DEPLOYMENT[@]}" \
  --set 'extraEnv[0].name=INDICO_ROOMS_CACHE_DIR' --set 'extraEnv[0].value=/tmp/x'

# pixi + conda-forge runtime.
expect_contains "pixi.toml pins the chart's appVersion (${APP_VERSION})" "indico-mcp = \"==${APP_VERSION}\"" \
  "${CONFIGMAP[@]}"
expect_contains "indicoMcp.version overrides the pin" 'indico-mcp = "==1.2.3"' \
  "${CONFIGMAP[@]}" --set indicoMcp.version=1.2.3
expect_line "pixi.toml targets linux-64 and linux-aarch64 by default" \
  '    platforms = ["linux-64","linux-aarch64"]' "${CONFIGMAP[@]}"
expect_line "indicoMcp.platforms overrides the platforms" '    platforms = ["linux-64"]' \
  "${CONFIGMAP[@]}" --set 'indicoMcp.platforms={linux-64}'
expect_render_error "an empty indicoMcp.platforms is refused" "indicoMcp.platforms must list" \
  "${CONFIGMAP[@]}" --set 'indicoMcp.platforms=null'
# caio (fastmcp -> aiofile) needs glibc 2.34 on linux-aarch64, above pixi's
# default floor; without it the solve fails for every listed platform.
expect_line "pixi.toml declares the glibc 2.34 floor" '    libc = "2.34"' "${CONFIGMAP[@]}"
expect_contains "pixiLockContent is mounted" "pixi.lock: |" "${CONFIGMAP[@]}" \
  --set indicoMcp.pixiLockContent=lock
expect_contains "pixiLockContent installs --locked" "pixi install --locked --manifest-path" \
  "${DEPLOYMENT[@]}" --set indicoMcp.pixiLockContent=lock
expect_absent "no --locked without a lock" "--locked" "${DEPLOYMENT[@]}"
expect_line "extraPixiDependencies are TOML-quoted" '    "ca-policy-lcg" = "\">=1.0\""' \
  "${CONFIGMAP[@]}" --set-string 'indicoMcp.extraPixiDependencies.ca-policy-lcg=">=1.0"'

# Non-root on a read-only root filesystem: pixi writes only to the
# /workspace emptyDir (HOME, so its cache too) and /tmp.
expect_line "runs as non-root" "            runAsNonRoot: true" "${DEPLOYMENT[@]}"
expect_line "runs as uid 1000" "            runAsUser: 1000" "${DEPLOYMENT[@]}"
expect_line "read-only root filesystem" "            readOnlyRootFilesystem: true" "${DEPLOYMENT[@]}"
expect_line "no privilege escalation" "            allowPrivilegeEscalation: false" "${DEPLOYMENT[@]}"
expect_line "drops all capabilities" "              - ALL" "${DEPLOYMENT[@]}"
expect_line "seccomp RuntimeDefault" "              type: RuntimeDefault" "${DEPLOYMENT[@]}"
expect_line "HOME is the writable workspace" "              value: /workspace" "${DEPLOYMENT[@]}"
expect_line "/tmp is an emptyDir" "              mountPath: /tmp" "${DEPLOYMENT[@]}"
expect_line "extraVolumes are rendered" "          name: ca-bundle" "${DEPLOYMENT[@]}" \
  --set 'extraVolumes[0].name=ca-bundle' --set 'extraVolumes[0].configMap.name=ca'
expect_line "extraVolumeMounts are rendered" "            - mountPath: /etc/ca" "${DEPLOYMENT[@]}" \
  --set 'extraVolumeMounts[0].name=ca-bundle' --set 'extraVolumeMounts[0].mountPath=/etc/ca'
expect_line "pod does not mount a service account token" "      automountServiceAccountToken: false" \
  "${DEPLOYMENT[@]}"
expect_line "a created ServiceAccount does not automount its token" "automountServiceAccountToken: false" \
  "${SERVICE_ACCOUNT[@]}" --set serviceAccount.create=true
expect_line "helm test pod does not mount a service account token" "  automountServiceAccountToken: false" \
  "${TEST_POD[@]}"
expect_line "helm test pod runs as non-root" "    runAsNonRoot: true" "${TEST_POD[@]}"
expect_line "helm test pod has a read-only root filesystem" "        readOnlyRootFilesystem: true" \
  "${TEST_POD[@]}"

# Images are pinned by digest (tag@sha256:<64 hex>), so a re-pushed tag
# cannot change what runs.
DIGEST='@sha256:[0-9a-f]{64}'
expect_match "init container pixi image is pinned by digest" \
  "          image: \"ghcr\.io/prefix-dev/pixi:[^@\"]+${DIGEST}\"" "${DEPLOYMENT[@]}"
if [[ "$(render "${DEPLOYMENT[@]}" | grep -cE "image: \"ghcr\.io/prefix-dev/pixi:[^@\"]+${DIGEST}\"")" == 2 ]]; then
  pass "init and main containers both use the pinned pixi image"
else
  fail "init and main containers both use the pinned pixi image"
fi
expect_match "helm test pod busybox image is pinned by digest" \
  "      image: busybox:[^@]+${DIGEST}" "${TEST_POD[@]}"

# Service and labels: what a NetworkPolicy selecting the pods and a gateway
# calling http://indico-mcp.<namespace>.svc.cluster.local:80/mcp expect.
expect_line "service is named after the release" "  name: indico-mcp" "${SERVICE[@]}"
expect_line "fullnameOverride renames the service" "  name: indico" "${SERVICE[@]}" \
  --set fullnameOverride=indico
expect_line "service listens on port 80" "      port: 80" "${SERVICE[@]}"
expect_contains "service targets the http port" "targetPort: http" "${SERVICE[@]}"
expect_contains "selector has app.kubernetes.io/name" "app.kubernetes.io/name: indico-mcp" "${SERVICE[@]}"
expect_contains "selector has app.kubernetes.io/instance" "app.kubernetes.io/instance: indico-mcp" "${SERVICE[@]}"

# Optional ingress, off by default; no NetworkPolicy in the chart.
expect_absent "no Ingress by default" "kind: Ingress"
expect_contains "ingress.enabled renders an Ingress" "kind: Ingress" \
  --set ingress.enabled=true --set ingress.host=indico-mcp.example.com
expect_absent "no ingressClassName by default" "ingressClassName" "${INGRESS[@]}"
expect_line "ingress.className sets ingressClassName" "  ingressClassName: nginx" "${INGRESS[@]}" \
  --set ingress.className=nginx
expect_absent "no Ingress annotations by default" "annotations:" "${INGRESS[@]}"
expect_contains "ingress.annotations are rendered" "cert-manager.io/cluster-issuer: letsencrypt-prod" \
  "${INGRESS[@]}" --set 'ingress.annotations.cert-manager\.io/cluster-issuer=letsencrypt-prod'
# NOTES.txt is not part of `helm template`, so render it with a client-side dry run.
notes() { helm install indico-mcp "${CHART}" --dry-run=client "$@" | sed -n '/^NOTES:/,$p'; }
if notes --set ingress.enabled=true --set ingress.host=indico-mcp.example.com |
  grep -qF "TLS uses the Secret indico-mcp-tls. It must exist"; then
  pass "NOTES warn that the Ingress TLS Secret must exist"
else
  fail "NOTES warn that the Ingress TLS Secret must exist"
fi
if notes --set ingress.enabled=true --set ingress.host=indico-mcp.example.com \
  --set ingress.tls.enabled=false | grep -qF "TLS uses the Secret"; then
  fail "no TLS Secret warning when Ingress TLS is off"
else
  pass "no TLS Secret warning when Ingress TLS is off"
fi
expect_render_error "ingress.enabled requires ingress.host" "requires ingress.host" --set ingress.enabled=true
expect_absent "no NetworkPolicy" "kind: NetworkPolicy"

if ((failures > 0)); then
  echo "${failures} check(s) failed"
  exit 1
fi
echo "all checks passed"
