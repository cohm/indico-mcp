# indico-mcp Helm chart

Deploys [indico-mcp](https://github.com/cohm/indico-mcp) over **HTTP transport**
on Kubernetes. The server holds no Indico credential: every request carries the
caller's own Indico token as the bearer, which the server verifies against
Indico's `/api/user/` before any tool runs. The chart never renders a Secret or
a shared `INDICO_TOKEN`, and refuses one passed through `extraEnv`.

There is no published indico-mcp container image: an init container runs the
`ghcr.io/prefix-dev/pixi` image and installs the pinned `indicoMcp.version` from
conda-forge into a shared volume at pod startup.

## Quick start

```bash
helm install indico-mcp ./charts/indico-mcp \
  --namespace mcp --create-namespace \
  --set indico.baseUrl=https://indico.cern.ch
```

The MCP endpoint is then `http://indico-mcp.mcp.svc.cluster.local:80/mcp`, for
an MCP gateway to front. Set `ingress.enabled=true` and `ingress.host` to expose
it directly.

## Values

| Key                                         | Default                     | Description                                                           |
| ------------------------------------------- | --------------------------- | --------------------------------------------------------------------- |
| `image.repository`                          | `ghcr.io/prefix-dev/pixi`   | Image the init + main containers run (no published indico-mcp image)  |
| `image.tag`                                 | `0.69.0-jammy@sha256:…`     | pixi image tag, pinned by digest                                      |
| `image.pullPolicy`                          | `IfNotPresent`              | Image pull policy                                                     |
| `imagePullSecrets`                          | `[]`                        | Pull secrets for the pixi image                                       |
| `nameOverride` / `fullnameOverride`         | `""`                        | Override the chart name / the full resource name                      |
| `indicoMcp.version`                         | `0.1.0`                     | indico-mcp release pinned into the rendered `pixi.toml`               |
| `indicoMcp.platforms`                       | `[linux-64, linux-aarch64]` | Platforms `pixi.toml` targets; pixi solves every one listed           |
| `indicoMcp.extraPixiDependencies`           | `{}`                        | Extra conda-forge deps merged into `pixi.toml` (name -> spec)         |
| `indicoMcp.pixiLockContent`                 | `""`                        | Frozen `pixi.lock` for reproducible installs (`--set-file`)           |
| `replicaCount`                              | `1`                         | Deployment replicas (the server is stateless)                         |
| `readOnly`                                  | `true`                      | Hide `book_room` (`--read-only`)                                      |
| `server.host`                               | `0.0.0.0`                   | Bind address (`--host`)                                               |
| `server.port`                               | `8000`                      | MCP HTTP port, also serves `/healthz` (`--port`)                      |
| `server.authCacheTtl`                       | `""`                        | Whole seconds to cache a token check (`--auth-cache-ttl`); empty = 60 |
| `indico.baseUrl`                            | `https://indico.cern.ch`    | The Indico instance (`INDICO_BASE_URL`)                               |
| `extraArgs`                                 | `[]`                        | Extra `indico-mcp` arguments                                          |
| `extraEnv`                                  | `[]`                        | Extra `corev1.EnvVar`s; `INDICO_TOKEN`/`INDICO_<NAME>_TOKEN` refused  |
| `extraVolumes` / `extraVolumeMounts`        | `[]`                        | Extra volumes / mounts for the main container (verbatim)              |
| `ingress.enabled`                           | `false`                     | Create an Ingress                                                     |
| `ingress.className`                         | `""`                        | IngressClass; empty uses the cluster default                          |
| `ingress.host`                              | `""`                        | External hostname (required when `ingress.enabled`)                   |
| `ingress.annotations`                       | `{}`                        | Ingress annotations, e.g. a cert-manager issuer                       |
| `ingress.tls.enabled`                       | `true`                      | Enable TLS on the Ingress                                             |
| `ingress.tls.secretName`                    | `""`                        | TLS Secret name; defaults to `<fullname>-tls`                         |
| `service.type`                              | `ClusterIP`                 | Service type                                                          |
| `service.port`                              | `80`                        | Service port mapped to `server.port`                                  |
| `serviceAccount.create`                     | `false`                     | Create a ServiceAccount                                               |
| `serviceAccount.name`                       | `""`                        | ServiceAccount name (default SA when empty and not created)           |
| `serviceAccount.annotations`                | `{}`                        | ServiceAccount annotations                                            |
| `resources` / `initResources`               | see values                  | Main / pixi-install container resources                               |
| `podAnnotations` / `podLabels`              | `{}`                        | Extra pod metadata                                                    |
| `nodeSelector` / `tolerations` / `affinity` | `{}` / `[]` / `{}`          | Scheduling controls                                                   |
| `podSecurityContext`                        | `{}`                        | Pod-level securityContext (verbatim)                                  |
| `securityContext`                           | non-root, read-only root    | Container securityContext for init + main containers (uid 1000)       |

Pods do not mount a ServiceAccount token
(`automountServiceAccountToken: false`): the server never calls the Kubernetes
API. The chart has no NetworkPolicy (deployments add their own), and no
ServiceMonitor or Grafana dashboard: indico-mcp exposes no `/metrics` endpoint.

## Freezing the deployed version

By default `pixi install` resolves dependencies from conda-forge at each pod
start, so versions can drift between pods and every pod needs egress to
conda-forge. For reproducible rollouts, generate a lock against the rendered
`pixi.toml` after a release and feed it back in:

```bash
helm template a ./charts/indico-mcp --show-only templates/configmap.yaml \
  | yq '.data["pixi.toml"]' > /tmp/pixi.toml
pixi lock --manifest-path /tmp/pixi.toml          # writes /tmp/pixi.lock
helm upgrade indico-mcp ./charts/indico-mcp \
  --reuse-values --set-file indicoMcp.pixiLockContent=/tmp/pixi.lock
```

Full documentation: see the project docs, "Deploying with Helm".
