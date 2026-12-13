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
`indico-mcp --transport http` from that environment.

!!! note "Needs a conda-forge release"

    The chart installs indico-mcp from conda-forge, so it can only deploy a
    version that has been released to PyPI and built by the conda-forge
    feedstock (submitted in
    [conda-forge/staged-recipes#36091](https://github.com/conda-forge/staged-recipes/pull/36091)).

## Prerequisites

- A Kubernetes cluster and Helm 3+.
- Egress from the pod on port 443, to conda-forge (the install at each pod
  start, see [Freezing the deployed version](#freezing-the-deployed-version))
  and to the Indico instance.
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

## Deploying from a release tag

The chart is not published to a Helm repository; it lives in this repository at
`charts/indico-mcp`. Deploy it from a release tag (`vX.Y.Z`), not from `main`.
Each release moves the chart's `version`, its `appVersion` and
`indicoMcp.version` together, so a tag pins a chart and the indico-mcp release
it installs as a matching pair. A commit on `main` may carry template changes
under the previous chart version, which tools that cache charts by version would
skip.

```bash
git clone --depth 1 --branch vX.Y.Z https://github.com/cohm/indico-mcp
helm install indico-mcp ./indico-mcp/charts/indico-mcp -n mcp --create-namespace
```

A GitOps tool does the same with a git source pinned to the tag and the chart
path `./charts/indico-mcp`; bump the tag to upgrade.

## Exposing it directly

To let MCP clients reach the server without a gateway, enable the Ingress. Each
client then sends its own Indico token:

```bash
helm upgrade indico-mcp ./charts/indico-mcp --reuse-values \
  --set ingress.enabled=true \
  --set ingress.host=indico-mcp.example.com
```

The Ingress sets no `ingressClassName` and no annotations unless you give them,
so the cluster's default IngressClass serves it. TLS is on, with the certificate
in the Secret `<fullname>-tls` (or `ingress.tls.secretName`), which must exist.
To have cert-manager issue it, and to pick an ingress class:

```yaml
ingress:
  enabled: true
  host: indico-mcp.example.com
  className: nginx
  annotations:
    cert-manager.io/cluster-issuer: letsencrypt-prod
```

A client then connects with:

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

## Behind an MCP gateway

A gateway in the cluster reaches the server through its Service, so leave
`ingress.enabled=false`. The gateway must forward each user's own Indico token
as the bearer; the server refuses a call without one.
[Behind an MCP gateway](http-deployment.md#behind-an-mcp-gateway-an-example-from-one-site)
in the HTTP deployment page shows one site's setup, with the Indico OAuth
application and the gateway's configuration.

The chart ships no NetworkPolicy. To admit only the gateway, add one next to the
release; this one also allows DNS and egress on port 443 (conda-forge for the
install at pod start, and the Indico instance). Replace the gateway's pod labels
with your own:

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
              app.kubernetes.io/name: my-mcp-gateway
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
`RuntimeDefault` seccomp profile. Pods do not mount a ServiceAccount token
(`automountServiceAccountToken: false` on the pod and on a ServiceAccount the
chart creates), since the server never calls the Kubernetes API.

pixi only writes to the manifest directory (`/workspace/.pixi`) and its package
cache (`~/.cache/rattler`). The chart sets `HOME=/workspace` in both containers,
so the cache lands on the same `/workspace` emptyDir as the environment, and
mounts an emptyDir at `/tmp`. With that, `pixi install`, `pixi shell-hook` and
`indico-mcp` all run unprivileged (checked with the
`ghcr.io/prefix-dev/pixi:0.69.0-jammy` image as uid 1000 with a read-only root
filesystem: install, then serve `/healthz` from a second container sharing the
volume). The cache and environment take about 500 MiB of the `/workspace`
emptyDir.

## Images

Both images are pinned by digest as well as tag: the pixi image as
`image.tag: "0.69.0-jammy@sha256:..."`, and the busybox image of the `helm test`
pod. A tag that is pushed again upstream therefore cannot change what runs. To
use another pixi image, set `image.tag` to the new tag with its digest, which
`docker buildx imagetools inspect ghcr.io/prefix-dev/pixi:<tag>` prints.

## Freezing the deployed version

!!! warning "Without a lock, every pod start resolves dependencies afresh"

    The chart ships `pixi.toml`, which pins only `indicoMcp.version`, and **no
    `pixi.lock`**. Unless you set `indicoMcp.pixiLockContent`, each pod start
    runs `pixi install`, which resolves indico-mcp's dependencies from
    conda-forge at that moment. Two pods, or one pod before and after a
    restart, can end up with different dependency versions, and every pod
    needs egress to conda-forge to start at all.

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
container rather than being silently re-solved. Pods still download the locked
packages from conda-forge at start, so they still need egress, but they all get
the same versions. Regenerate the lock whenever you change `indicoMcp.version`
or `indicoMcp.extraPixiDependencies`.

## Verifying and validating the chart

```bash
pixi run -e helm helm-lint       # helm lint, with and without the ingress
pixi run -e helm helm-test       # render the chart and check args, env, service, labels
pixi run -e helm helm-template   # render with default values
helm test indico-mcp -n mcp      # run the /healthz test hook against a live release
```

The `helm test` hook is a busybox pod that fetches `/healthz` through the
Service. A NetworkPolicy that admits only the gateway, like the one above,
blocks it, so the hook times out there; allow ingress from the test pod (it
carries the release's labels) or check `/healthz` another way, e.g. with
`kubectl port-forward`.

## Uninstall

```bash
helm uninstall indico-mcp -n mcp
```
