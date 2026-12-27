#!/usr/bin/env bash
# Deploys the checked-out commit to the k3s node this runs on. Safe to repeat.
# Called by /opt/opspilot/deploy.sh (see deploy/terraform/cloud-init.yaml), which checks out the
# commit and sets OPSPILOT_HOST, OPSPILOT_PROFILE and AWS_DEFAULT_REGION.
set -euo pipefail
cd "$(dirname "$0")/../.."
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
sha=$(git rev-parse HEAD)
lite=()
mon_lite=()
if [ "${OPSPILOT_PROFILE:-cloud}" = cloud-lite ]; then
  lite=(-f deploy/helm/opspilot/values-cloud-lite.yaml)
  mon_lite=(-f deploy/monitoring/values-cloud-lite.yaml)
fi

# ── secrets: SSM Parameter Store → Kubernetes. Never printed, never in process arguments. ──
umask 077
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
aws ssm get-parameters-by-path --path /opspilot --with-decryption --output json > "$tmp/ssm.json"
param() { # empty when missing or still the Terraform placeholder
  jq -r --arg n "/opspilot/$1" \
    '.Parameters[] | select(.Name == $n and .Value != "unset") | .Value' "$tmp/ssm.json"
}
for name in GEMINI_API_KEY WEBHOOK_TOKEN BASIC_AUTH_HTPASSWD; do
  [ -n "$(param "$name")" ] || { echo "SSM parameter /opspilot/$name is not set" >&2; exit 1; }
done
for ns in opspilot demo monitoring; do
  kubectl create namespace "$ns" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
done
apply_secret() { # namespace name env-file
  kubectl -n "$1" create secret generic "$2" --from-env-file="$3" --dry-run=client -o yaml \
    | kubectl apply -f - >/dev/null
}
# The database password is generated once and stays in the cluster.
if ! kubectl -n opspilot get secret opspilot-postgres >/dev/null 2>&1; then
  printf 'POSTGRES_USER=opspilot\nPOSTGRES_PASSWORD=%s\nPOSTGRES_DB=opspilot\n' \
    "$(openssl rand -hex 24)" > "$tmp/pg.env"
  apply_secret opspilot opspilot-postgres "$tmp/pg.env"
fi
password=$(kubectl -n opspilot get secret opspilot-postgres \
  -o jsonpath='{.data.POSTGRES_PASSWORD}' | base64 -d)
{
  echo "OPSPILOT_DATABASE_URL=postgresql+asyncpg://opspilot:$password@postgres:5432/opspilot"
  echo "OPSPILOT_PUBLIC_URL=https://$OPSPILOT_HOST"
  for name in GEMINI_API_KEY WEBHOOK_TOKEN SLACK_BOT_TOKEN SLACK_APP_TOKEN GITHUB_TOKEN; do
    value=$(param "$name")
    [ -z "$value" ] || echo "OPSPILOT_$name=$value"
  done
} > "$tmp/app.env"
apply_secret opspilot opspilot-secrets "$tmp/app.env"
printf 'token=%s\n' "$(param WEBHOOK_TOKEN)" > "$tmp/webhook.env"
apply_secret monitoring opspilot-webhook "$tmp/webhook.env"
param BASIC_AUTH_HTPASSWD > "$tmp/users"
kubectl -n opspilot create secret generic opspilot-basic-auth --from-file=users="$tmp/users" \
  --dry-run=client -o yaml | kubectl apply -f - >/dev/null
grafana=$(param GRAFANA_ADMIN_PASSWORD)
if [ -n "$grafana" ]; then
  printf 'admin-user=admin\nadmin-password=%s\n' "$grafana" > "$tmp/grafana.env"
  apply_secret monitoring grafana-admin "$tmp/grafana.env"
fi
bash deploy/monitoring/ensure-secrets.sh # random Grafana password when none is set
slack=false
[ -z "$(param SLACK_BOT_TOKEN)" ] || [ -z "$(param SLACK_APP_TOKEN)" ] || slack=true

# ── releases: --rollback-on-failure undoes a release that does not become ready ──
upgrade() { helm upgrade --install --rollback-on-failure --wait --timeout 10m "$@"; }
upgrade cert-manager oci://quay.io/jetstack/charts/cert-manager -n cert-manager --create-namespace \
  --set crds.enabled=true
kubectl apply -f deploy/cloud/cluster-issuer.yaml
upgrade kube-prometheus-stack kube-prometheus-stack \
  --repo https://prometheus-community.github.io/helm-charts -n monitoring \
  -f deploy/monitoring/values-local.yaml -f deploy/monitoring/values-cloud.yaml "${mon_lite[@]}" \
  --set "grafana.ingress.hosts={$OPSPILOT_HOST}"
make monitoring-config KUBE_CONTEXT="$(kubectl config current-context)"
upgrade demo-shop deploy/helm/demo-shop -n demo
make chart-files
upgrade opspilot deploy/helm/opspilot -n opspilot \
  -f deploy/helm/opspilot/values-cloud.yaml "${lite[@]}" \
  --set image.tag="$sha" --set ingress.host="$OPSPILOT_HOST" --set slackbot.enabled="$slack"
echo "deployed $sha to https://$OPSPILOT_HOST"
