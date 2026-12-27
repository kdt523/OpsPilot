{{- define "opspilot.image" -}}
{{ .Values.image.registry }}/opspilot-api:{{ .Values.image.tag }}
{{- end -}}

{{- define "opspilot.podSecurity" -}}
securityContext:
  runAsNonRoot: true
  runAsUser: 10001
  runAsGroup: 10001
  seccompProfile: { type: RuntimeDefault }
{{- end -}}

{{- define "opspilot.containerSecurity" -}}
securityContext:
  allowPrivilegeEscalation: false
  readOnlyRootFilesystem: true
  capabilities: { drop: [ALL] }
{{- end -}}

{{- define "opspilot.podAnnotations" -}}
annotations:
  # New runbooks restart the pods, and the worker indexes them on startup.
  opspilot/runbooks: {{ (.Files.Glob "files/runbooks/*.md").AsConfig | sha256sum | trunc 16 | quote }}
  {{- if .Values.restartOnUpgrade }}
  opspilot/rolled-at: {{ now | date "2006-01-02T15:04:05Z07:00" | quote }}
  {{- end }}
{{- end -}}

{{- define "opspilot.volumes" -}}
volumeMounts:
  - { name: tmp, mountPath: /tmp }
  - { name: runbooks, mountPath: /runbooks, readOnly: true }
{{- end -}}

{{/* Secrets come from `make secrets` (local) or SSM (cloud); plain settings override them here. */}}
{{- define "opspilot.env" -}}
envFrom:
  - secretRef: { name: opspilot-secrets }
env:
  - { name: OPSPILOT_TARGET_NAMESPACES, value: {{ .Values.targetNamespaces | quote }} }
  - { name: OPSPILOT_DEV_MODE, value: {{ .Values.devMode | quote }} }
  - { name: OPSPILOT_AUTO_APPROVE, value: {{ .Values.evalMode | quote }} }
  - { name: OPSPILOT_ABLATION, value: {{ .Values.ablation | quote }} }
  - { name: OPSPILOT_LLM_MODE, value: {{ .Values.llm.mode | quote }} }
  - { name: OPSPILOT_LLM_CASSETTE, value: {{ .Values.llm.cassette | quote }} }
  {{- with .Values.llm.primaryModel }}
  - { name: OPSPILOT_LLM_PRIMARY_MODEL, value: {{ . | quote }} }
  {{- end }}
  {{- with .Values.llm.fallbackModel }}
  - { name: OPSPILOT_LLM_FALLBACK_MODEL, value: {{ . | quote }} }
  {{- end }}
  {{- with .Values.llm.rpm }}
  - { name: OPSPILOT_LLM_RPM, value: {{ . | quote }} }
  {{- end }}
  {{- with .Values.llm.dailyCap }}
  - { name: OPSPILOT_LLM_DAILY_CAP, value: {{ . | quote }} }
  {{- end }}
{{- end -}}
