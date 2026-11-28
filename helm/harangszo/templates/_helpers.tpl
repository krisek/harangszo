{{- define "harangszo.image" -}}
{{ .Values.image.repository }}:{{ .Values.image.tag | default .Chart.AppVersion }}
{{- end -}}
{{- define "harangszo.labels" -}}
app.kubernetes.io/name: harangszo
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end -}}
{{- define "harangszo.dbhost" -}}
{{ .Release.Name }}-postgres
{{- end -}}
