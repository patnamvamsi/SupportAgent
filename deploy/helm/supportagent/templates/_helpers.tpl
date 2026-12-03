{{/* The release's name, trimmed for Kubernetes names. */}}
{{- define "supportagent.fullname" -}}
{{- if contains .Chart.Name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "supportagent.labels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{- define "supportagent.selector" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{/* The image, by digest when one is given. */}}
{{- define "supportagent.image" -}}
{{- if .Values.image.digest -}}
{{ .Values.image.repository }}@{{ .Values.image.digest }}
{{- else -}}
{{ .Values.image.repository }}:{{ .Values.image.tag | default .Chart.AppVersion }}
{{- end -}}
{{- end -}}

{{- define "supportagent.configMap" -}}
{{ .Values.existingConfigMap | default (printf "%s-config" (include "supportagent.fullname" .)) }}
{{- end -}}

{{- define "supportagent.catalogMap" -}}
{{ .Values.existingCatalogConfigMap | default (printf "%s-catalog" (include "supportagent.fullname" .)) }}
{{- end -}}

{{- define "supportagent.claim" -}}
{{ .Values.persistence.existingClaim | default (printf "%s-local" (include "supportagent.fullname" .)) }}
{{- end -}}

{{/* What the app and the migrate step share: secrets, the database URL, mounts. */}}
{{- define "supportagent.env" -}}
envFrom:
  - secretRef: {name: {{ required "existingSecret: a Secret with the variables your config names" .Values.existingSecret }}}
{{- if eq .Values.database.mode "sqlite" }}
env:
  - {name: SUPPORTAGENT_DB_URL, value: {{ printf "sqlite:///%s" .Values.database.sqlite.path | quote }}}
{{- end }}
{{- end -}}

{{- define "supportagent.mounts" -}}
volumeMounts:
  - {name: config, mountPath: /app/supportagent.yaml, subPath: supportagent.yaml, readOnly: true}
  - {name: catalog, mountPath: /app/catalog, readOnly: true}
  - {name: local, mountPath: /app/local}
  - {name: tmp, mountPath: /tmp}
{{- end -}}

{{/* The pod's service account: the one created, the one named, or the namespace default. */}}
{{- define "supportagent.serviceAccount" -}}
{{- if .Values.serviceAccount.create -}}
{{ .Values.serviceAccount.name | default (include "supportagent.fullname" .) }}
{{- else -}}
{{ .Values.serviceAccount.name | default "default" }}
{{- end -}}
{{- end -}}
