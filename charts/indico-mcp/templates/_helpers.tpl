{{/*
Expand the name of the chart.
*/}}
{{- define "indico-mcp.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
*/}}
{{- define "indico-mcp.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Chart name and version label value.
*/}}
{{- define "indico-mcp.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "indico-mcp.labels" -}}
helm.sh/chart: {{ include "indico-mcp.chart" . }}
{{ include "indico-mcp.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels. Kept stable (name + instance) so external selectors keyed on
app.kubernetes.io/name=indico-mcp continue to match.
*/}}
{{- define "indico-mcp.selectorLabels" -}}
app.kubernetes.io/name: {{ include "indico-mcp.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
ServiceAccount name to use.
*/}}
{{- define "indico-mcp.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "indico-mcp.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
Validate values. Fails the render early with a clear message rather than
producing a manifest the server would reject at startup.
*/}}
{{- define "indico-mcp.validate" -}}
{{- /* The server reads INDICO_TOKEN, or INDICO_<NAME.upper()>_TOKEN for an
instance name of [A-Za-z0-9_-]; match any case so no spelling slips past. */ -}}
{{- range .Values.extraEnv -}}
{{- if regexMatch "^INDICO_([A-Za-z0-9_-]+_)?TOKEN$" (.name | default "") -}}
{{- fail (printf "extraEnv %s would give the server a shared Indico token; HTTP mode authenticates each caller with their own token and refuses to start with one" .name) -}}
{{- end -}}
{{- end -}}
{{- $ttl := .Values.server.authCacheTtl -}}
{{- if and (not (kindIs "invalid" $ttl)) (ne (toString $ttl) "") -}}
{{- if not (regexMatch "^[0-9]+$" (toString $ttl)) -}}
{{- fail (printf "server.authCacheTtl must be a non-negative whole number of seconds, got %v" $ttl) -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/*
Build the `indico-mcp` argument string from values. Each argument is
single-quoted (embedded quotes escaped) so extraArgs reach the server verbatim
through the container's `sh -c`.
*/}}
{{- define "indico-mcp.args" -}}
{{- include "indico-mcp.validate" . -}}
{{- $args := list "--transport" "http"
    "--host" (.Values.server.host | toString)
    "--port" (.Values.server.port | toString) -}}
{{- if .Values.readOnly -}}
{{- $args = append $args "--read-only" -}}
{{- end -}}
{{- /* Unset (null or "") means the server's default; validate checked the rest. */ -}}
{{- $ttl := .Values.server.authCacheTtl -}}
{{- if and (not (kindIs "invalid" $ttl)) (ne (toString $ttl) "") -}}
{{- $args = append $args "--auth-cache-ttl" -}}
{{- $args = append $args (toString $ttl) -}}
{{- end -}}
{{- range .Values.extraArgs -}}
{{- $args = append $args (. | toString) -}}
{{- end -}}
{{- $quoted := list -}}
{{- range $args -}}
{{- $quoted = append $quoted (printf "'%s'" (replace "'" "'\\''" .)) -}}
{{- end -}}
{{- $quoted | join " " -}}
{{- end }}

{{/*
Environment shared by the pixi-install and main containers. HOME points at the
/workspace emptyDir, so pixi's package cache (~/.cache/rattler) lands on the
same writable volume as the environment: the containers run as a non-root
user with a read-only root filesystem, and the image's HOME (/root) is
neither writable nor theirs.
*/}}
{{- define "indico-mcp.pixiEnv" -}}
- name: HOME
  value: /workspace
{{- end }}
