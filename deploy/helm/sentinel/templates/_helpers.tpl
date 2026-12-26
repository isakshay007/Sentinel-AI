{{- /* Labels for one component: include "sentinel.labels" (list . "backend") */ -}}
{{- define "sentinel.labels" -}}
{{- $ctx := index . 0 -}}
app.kubernetes.io/name: sentinel
app.kubernetes.io/component: {{ index . 1 }}
app.kubernetes.io/part-of: sentinel
app.kubernetes.io/managed-by: {{ $ctx.Release.Service }}
helm.sh/chart: {{ $ctx.Chart.Name }}-{{ $ctx.Chart.Version }}
{{- end }}

{{- define "sentinel.selector" -}}
app.kubernetes.io/name: sentinel
app.kubernetes.io/component: {{ index . 1 }}
{{- end }}

{{- /* Services behind the Ingress: container-native load balancing, IAP on every request (backendconfig.yaml) */ -}}
{{- define "sentinel.lbAnnotations" -}}
{{- if .Values.ingress.host }}
cloud.google.com/neg: '{"ingress": true}'
cloud.google.com/backend-config: '{"default": "sentinel-iap"}'
{{- end }}
{{- end }}

{{- /* The release: the commit whose image runs, cut to what a label may hold */ -}}
{{- define "sentinel.release" -}}
{{- .Values.rollout.release | default .Values.image.tag | trunc 63 -}}
{{- end }}
