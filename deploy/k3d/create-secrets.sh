#!/usr/bin/env bash
# `make secrets`: turn .env into the Kubernetes Secrets OpsPilot needs (idempotent).
#   opspilot/opspilot-secrets    every non-empty OPSPILOT_* line of .env
#   opspilot/opspilot-postgres   user, password and database taken from OPSPILOT_DATABASE_URL
#   monitoring/opspilot-webhook  the bearer token Alertmanager sends
set -euo pipefail
cd "$(dirname "$0")/../.."

[ -f .env ] || { echo "no .env: run 'cp .env.example .env' and fill it in" >&2; exit 1; }

# Values never appear in process arguments; the files are private and removed on exit.
umask 077
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

# Drop CRs, comments and empty values; strip surrounding quotes as pydantic-settings does.
tr -d '\r' < .env | { grep -E '^OPSPILOT_[A-Z0-9_]+=.+' || true; } \
  | sed -E "s/^([^=]+)=\"(.*)\"$/\1=\2/; s/^([^=]+)='(.*)'$/\1=\2/" > "$tmp/app.env"

value() { sed -n "s/^$1=//p" "$tmp/app.env" | tail -n 1; }

missing=0
for key in OPSPILOT_GEMINI_API_KEY OPSPILOT_WEBHOOK_TOKEN; do
  [ -n "$(value "$key")" ] || { echo ".env: $key is required" >&2; missing=1; }
done
[ "$missing" -eq 0 ] || exit 1

url=$(value OPSPILOT_DATABASE_URL)
if [ -z "$url" ]; then
  url=postgresql+asyncpg://opspilot:opspilot@postgres:5432/opspilot
  echo "OPSPILOT_DATABASE_URL=$url" >> "$tmp/app.env"
fi
if ! [[ $url =~ ^postgresql\+asyncpg://([^:/@%]+):([^@%]+)@[^/]+/([A-Za-z0-9_]+)$ ]]; then
  echo ".env: OPSPILOT_DATABASE_URL must look like postgresql+asyncpg://user:password@host:5432/db (no %-escapes)" >&2
  exit 1
fi
printf 'POSTGRES_USER=%s\nPOSTGRES_PASSWORD=%s\nPOSTGRES_DB=%s\n' "${BASH_REMATCH[@]:1:3}" > "$tmp/pg.env"
printf 'token=%s\n' "$(value OPSPILOT_WEBHOOK_TOKEN)" > "$tmp/webhook.env"

apply() { # namespace name env-file
  kubectl create namespace "$1" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
  kubectl -n "$1" create secret generic "$2" --from-env-file="$3" --dry-run=client -o yaml \
    | kubectl apply -f - >/dev/null
  echo "applied secret $1/$2"
}
apply opspilot opspilot-secrets "$tmp/app.env"
apply opspilot opspilot-postgres "$tmp/pg.env"
apply monitoring opspilot-webhook "$tmp/webhook.env"
