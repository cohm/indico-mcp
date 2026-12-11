---
icon: lucide/ship-wheel
---

# Deploying with Helm

The chart at `charts/indico-mcp` deploys indico-mcp over **HTTP transport** on
Kubernetes, for many users at once, typically behind an MCP gateway.

The server holds no Indico credential. Every request carries the caller's own
Indico token as `Authorization: Bearer <token>`, which the server checks against
`<indico.baseUrl>/api/user/` before any tool runs (401 if Indico refuses it).
The chart therefore has no Secret and no token value, and it refuses to render
if `extraEnv` sets `INDICO_TOKEN` or `INDICO_<NAME>_TOKEN`: the server will not
start in HTTP mode with a shared token, since it would be served to every
caller.

There is no published indico-mcp image. An init container runs the
`ghcr.io/prefix-dev/pixi` image and installs the pinned `indicoMcp.version` from
conda-forge into a shared volume; the main container then runs
`indico-mcp --transport http` from that environment. This is the same runtime as
the rucio-mcp and ami-mcp charts.

!!! note "Needs a conda-forge release"

    The chart installs indico-mcp from conda-forge, so it can only deploy a
    version that has been released to PyPI and built by the conda-forge
    feedstock (submitted in
    [conda-forge/staged-recipes#36091](https://github.com/conda-forge/staged-recipes/pull/36091)).

## Prerequisites

- A Kubernetes cluster and Helm 3+.
- Egress from the pod on port 443, to conda-forge (the install at each pod
  start) and to the Indico instance.
- An ingress controller, only if you set `ingress.enabled=true`.

## Install

```bash
helm install indico-mcp ./charts/indico-mcp \
  --namespace mcp --create-namespace \
  --set indico.baseUrl=https://indico.cern.ch
```

With the release named `indico-mcp`, the Service is `indico-mcp` on port 80, so
the MCP endpoint is `http://indico-mcp.mcp.svc.cluster.local:80/mcp`. Pods carry
`app.kubernetes.io/name: indico-mcp` and `app.kubernetes.io/instance: <release>`
for NetworkPolicies to select.

The main settings:

| Value                 | Default                  | Effect                                                     |
| --------------------- | ------------------------ | ---------------------------------------------------------- |
| `indicoMcp.version`   | the chart's appVersion   | indico-mcp release installed from conda-forge              |
| `indico.baseUrl`      | `https://indico.cern.ch` | The one Indico instance served (`INDICO_BASE_URL`)         |
| `readOnly`            | `true`                   | `--read-only`: hides `book_room`                           |
| `server.authCacheTtl` | `""` (server default 60) | `--auth-cache-ttl`: seconds a successful token check lasts |
| `extraArgs`           | `[]`                     | Extra `indico-mcp` arguments                               |
| `extraEnv`            | `[]`                     | Extra environment variables (no Indico tokens)             |
| `ingress.enabled`     | `false`                  | Expose the server directly through an Ingress              |

HTTP mode always hides the tools that write to the server's disk
(`download_attachment`, `discover_rooms`) in favour of `get_attachment_content`;
`readOnly` additionally hides `book_room`. See the chart's README
(`charts/indico-mcp/README.md`) and `values.yaml` for every value.

## Exposing it directly

To let MCP clients reach the server without a gateway, enable the Ingress. Each
client then sends its own Indico token:

```bash
helm upgrade indico-mcp ./charts/indico-mcp --reuse-values \
  --set ingress.enabled=true \
  --set ingress.host=indico-mcp.example.com
```

```json
{
  "mcpServers": {
    "indico": {
      "type": "http",
      "url": "https://indico-mcp.example.com/mcp",
      "headers": { "Authorization": "Bearer <your Indico token>" }
    }
  }
}
```

## Deploying at an Analysis Facility with Flux

At the UChicago ATLAS AF, indico-mcp sits behind the AF MCP gateway (the
af-mcp-platform credential broker). The broker's oauth21-direct provider
`indico-cern` links each user's CERN Indico account, and the gateway forwards
that user's own Indico token as the bearer on every call. Flux deploys the chart
straight from a release tag of this repository; the chart is not published to a
Helm repository. Bump the tag (and `indicoMcp.version`, which a release keeps
equal to the chart's appVersion) together:

```yaml
---
apiVersion: source.toolkit.fluxcd.io/v1
kind: GitRepository
metadata:
  name: indico-mcp
spec:
  interval: 10m
  ref:
    tag: vX.Y.Z
  timeout: 20s
  url: https://github.com/cohm/indico-mcp
---
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: indico-mcp
spec:
  interval: 30m
  chart:
    spec:
      chart: ./charts/indico-mcp
      # Revision rebuilds the chart artifact on every GitRepository revision,
      # not only when Chart.yaml's version changes.
      reconcileStrategy: Revision
      sourceRef:
        kind: GitRepository
        name: indico-mcp
        namespace: mcp
      interval: 10m
  values:
    # indico-mcp release installed at pod startup via pixi; bump with the tag.
    indicoMcp:
      version: "X.Y.Z"
    # Every tool the AF exposes is a read-only lookup.
    readOnly: true
    indico:
      baseUrl: "https://indico.cern.ch"
    # Broker-only: no public route.
    ingress:
      enabled: false
```

The gateway's service entry points at the Service the release creates:

```yaml
- name: indico_service
  prefix: indico
  url: "http://indico-mcp.mcp.svc.cluster.local:80/mcp"
  transport: http
  auth_type: bearer # forwards the caller's linked Indico token
  trust_tier: user-tier # acts only with the caller's own Indico token
```

The chart ships no NetworkPolicy; the AF adds one next to the HelmRelease that
admits ingress only from the broker pods on port 8000, and allows egress to DNS
and to port 443 (conda-forge for the install at pod start, and indico.cern.ch):

```yaml
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: indico-mcp
spec:
  podSelector:
    matchLabels:
      app.kubernetes.io/name: indico-mcp
  policyTypes: [Ingress, Egress]
  ingress:
    - from:
        - podSelector:
            matchLabels:
              app.kubernetes.io/name: af-mcp-platform
              app.kubernetes.io/component: broker
      ports:
        - protocol: TCP
          port: 8000
  egress:
    - ports:
        - protocol: UDP
          port: 53
        - protocol: TCP
          port: 53
    - ports:
        - protocol: TCP
          port: 443
```

## Monitoring

indico-mcp exposes no `/metrics` endpoint, so the chart ships no ServiceMonitor
or Grafana dashboard. `/healthz` backs the liveness and readiness probes and the
`helm test` hook.

## Security context

`podSecurityContext` and `securityContext` (applied to both the init container
and the main container) are rendered as-is via `toYaml`. By default both
containers run as uid/gid 1000 (`runAsNonRoot`) on a read-only root filesystem,
with all Linux capabilities dropped, no privilege escalation and the
`RuntimeDefault` seccomp profile.

This is stricter than the rucio-mcp and ami-mcp charts, which run the pixi image
as root. pixi only writes to the manifest directory (`/workspace/.pixi`) and its
package cache (`~/.cache/rattler`). The chart sets `HOME=/workspace` in both
containers, so the cache lands on the same `/workspace` emptyDir as the
environment, and mounts an emptyDir at `/tmp`. With that, `pixi install`,
`pixi shell-hook` and `indico-mcp` all run unprivileged (checked with the
`ghcr.io/prefix-dev/pixi:0.69.0-jammy` image as uid 1000 with a read-only root
filesystem: install, then serve `/healthz` from a second container sharing the
volume). The cache and environment take about 500 MiB of the `/workspace`
emptyDir.

## Freezing the deployed version

The chart ships `pixi.toml` (pinning `indicoMcp.version`) but **no
`pixi.lock`**, so `pixi install` resolves dependencies fresh at each pod start.
For reproducible rollouts, generate a lock against the rendered `pixi.toml` and
feed it back in:

```bash
helm template a ./charts/indico-mcp --show-only templates/configmap.yaml \
  | yq '.data["pixi.toml"]' > /tmp/pixi.toml
pixi lock --manifest-path /tmp/pixi.toml          # writes /tmp/pixi.lock alongside it
helm upgrade indico-mcp ./charts/indico-mcp --reuse-values \
  --set-file indicoMcp.pixiLockContent=/tmp/pixi.lock
```

When `indicoMcp.pixiLockContent` is set, the lock is mounted next to `pixi.toml`
and pixi installs from it with `--locked`: a lock that no longer matches the
rendered `pixi.toml` (say, after changing `indicoMcp.version`) fails the init
container rather than being silently re-solved.

## Verifying and validating the chart

```bash
pixi run -e helm helm-lint       # helm lint, with and without the ingress
pixi run -e helm helm-test       # render the chart and check args, env, service, labels
pixi run -e helm helm-template   # render with default values
helm test indico-mcp -n mcp      # run the /healthz test hook against a live release
```

The `helm test` hook is a busybox pod that fetches `/healthz` through the
Service. A NetworkPolicy that admits only the gateway, like the AF's above,
blocks it, so the hook times out there; allow ingress from the test pod (it
carries the release's labels) or check `/healthz` another way, e.g. with
`kubectl port-forward`.

## Uninstall

```bash
helm uninstall indico-mcp -n mcp
```
