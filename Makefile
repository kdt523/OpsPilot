SHELL := /bin/bash
.SHELLFLAGS := -euo pipefail -c
.DEFAULT_GOAL := help

CLUSTER ?= opspilot
SHOP_IMAGE ?= ghcr.io/kdt523/opspilot-demo-shop
AGENT_IMAGE ?= ghcr.io/kdt523/opspilot-api
PROBE_IMAGE ?= ghcr.io/kdt523/opspilot-probe
DASHBOARD_IMAGE ?= ghcr.io/kdt523/opspilot-dashboard
# Every target that touches a cluster checks this first (see `context`).
KUBE_CONTEXT ?= k3d-$(CLUSTER)
# Extra flags for `make opspilot`, e.g. HELM_ARGS='--set evalMode=true'
HELM_ARGS ?=

.PHONY: help context chart-files model tools-check cluster-up cluster-down monitoring monitoring-config images secrets demo-shop opspilot up down \
        chaos reset eval eval-smoke test test-python test-go test-dashboard logs port-forward

help: ## List targets
	@grep -E '^[a-z-]+:.*##' $(MAKEFILE_LIST) | sed 's/:.*##/ -/'

tools-check: ## Verify required tools are installed
	@ok=1; \
	for t in docker k3d kubectl helm go uv node terraform; do \
	  if command -v $$t >/dev/null 2>&1; then printf '  ok       %s\n' $$t; \
	  else printf '  MISSING  %s\n' $$t; ok=0; fi; \
	done; \
	docker info >/dev/null 2>&1 && echo "  ok       docker daemon" || { echo "  MISSING  docker daemon running"; ok=0; }; \
	[ $$ok -eq 1 ] || { echo "tools-check failed (see README section 'Windows + WSL2 setup')"; exit 1; }

# kubectl and helm use the current context, which may belong to another project.
context:
	@current=$$(kubectl config current-context 2>/dev/null || true); \
	[ "$$current" = "$(KUBE_CONTEXT)" ] || { \
	  echo "current kubectl context is '$$current', expected '$(KUBE_CONTEXT)'"; \
	  echo "run: kubectl config use-context $(KUBE_CONTEXT)   (or 'make cluster-up' first)"; exit 1; }

cluster-up: ## Create the k3d cluster (idempotent)
	@if k3d cluster list $(CLUSTER) >/dev/null 2>&1; then echo "cluster $(CLUSTER) already exists"; \
	else k3d cluster create $(CLUSTER) --servers 1 --agents 0 -p "8080:80@loadbalancer" \
	  --k3s-arg "--disable=metrics-server@server:0"; fi

cluster-down: ## Delete the k3d cluster
	k3d cluster delete $(CLUSTER)

monitoring: context ## Install kube-prometheus-stack + alert rules
	helm repo add prometheus-community https://prometheus-community.github.io/helm-charts --force-update >/dev/null
	helm repo update >/dev/null
	bash deploy/monitoring/ensure-secrets.sh
	helm upgrade --install kube-prometheus-stack prometheus-community/kube-prometheus-stack \
	  -n monitoring --create-namespace -f deploy/monitoring/values-local.yaml --wait --timeout 10m
	$(MAKE) -s monitoring-config

monitoring-config: context ## Apply alert rules and Grafana dashboards
	kubectl apply -f deploy/monitoring/alert-rules.yaml -f deploy/monitoring/opspilot-rules.yaml
	kubectl -n monitoring create configmap opspilot-dashboards --from-file=deploy/monitoring/dashboards \
	  --dry-run=client -o yaml | kubectl label --local -f - grafana_dashboard=1 -o yaml | kubectl apply -f -

images: ## Build images and import into k3d
	docker build -t $(AGENT_IMAGE):dev agent
	docker build -t $(PROBE_IMAGE):dev probe
	docker build -t $(DASHBOARD_IMAGE):dev dashboard
	docker build -t $(SHOP_IMAGE):v1 demo-shop
	docker build -t $(SHOP_IMAGE):v2-bug --build-arg FAIL_RATE_DEFAULT=0.3 demo-shop
	k3d image import $(AGENT_IMAGE):dev $(PROBE_IMAGE):dev $(DASHBOARD_IMAGE):dev $(SHOP_IMAGE):v1 $(SHOP_IMAGE):v2-bug -c $(CLUSTER)

secrets: context ## Create K8s Secrets from .env
	bash deploy/k3d/create-secrets.sh

demo-shop: context ## Helm install demo-shop baseline
	kubectl create namespace demo --dry-run=client -o yaml | kubectl apply -f -
	helm upgrade --install demo-shop deploy/helm/demo-shop -n demo --wait --timeout 5m

# Helm can only read files inside the chart, so the runbooks are copied in (git-ignored).
chart-files:
	@rm -rf deploy/helm/opspilot/files && mkdir -p deploy/helm/opspilot/files/runbooks
	@cp runbooks/*.md deploy/helm/opspilot/files/runbooks/

model: ## Download the embedding model used by the tests (65 MB, once)
	cd agent && uv run python -m app.embeddings "$$HOME/.cache/fastembed"

opspilot: context chart-files ## Helm install OpsPilot
	@slack=$$(kubectl -n opspilot get secret opspilot-secrets --ignore-not-found \
	  -o go-template='{{if and .data.OPSPILOT_SLACK_BOT_TOKEN .data.OPSPILOT_SLACK_APP_TOKEN}}true{{end}}'); \
	helm upgrade --install opspilot deploy/helm/opspilot -n opspilot --create-namespace \
	  -f deploy/helm/opspilot/values-local.yaml --set slackbot.enabled=$${slack:-false} \
	  $(HELM_ARGS) --wait --timeout 5m

up: cluster-up monitoring images secrets demo-shop opspilot ## Whole local stack

down: cluster-down

chaos: context ## make chaos SCENARIO=<id>
	@test -n "$(SCENARIO)" || { echo "usage: make chaos SCENARIO=<id>  (list: cd agent && uv run python ../chaos/inject.py --list)"; exit 2; }
	cd agent && uv run python ../chaos/inject.py $(SCENARIO)

# --force replaces resources so out-of-band chaos edits are reverted (a plain helm patch ignores drift)
reset: context ## Reset demo-shop to baseline
	helm upgrade --install demo-shop deploy/helm/demo-shop -n demo --reset-values --force-replace --server-side=false --wait --timeout 5m

# Both deploy OpsPilot in eval mode (approvals are automatic) and put it back afterwards.
#   make eval EVAL_ARGS='--scenarios oom,redis-down --attempts 1'
#   make eval EVAL_ARGS='--resume <run id>'            continue after the daily LLM limit
#   make eval EVAL_HELM_ARGS='--set llm.primaryModel=gemini-3.5-flash-lite'
EVAL_ARGS ?= --scenarios all --attempts 3
EVAL_HELM_ARGS ?=
eval: context ## Full eval: 9 scenarios x 3 attempts (about 2.5 hours)
	$(MAKE) opspilot HELM_ARGS='--set evalMode=true $(EVAL_HELM_ARGS)'
	@status=0; (cd agent && PYTHONPATH=.. uv run python -m eval.runner $(EVAL_ARGS)) || status=$$?; \
	$(MAKE) opspilot; exit $$status

eval-smoke: ## Smoke eval: 5 scenarios, 1 attempt each (about 25 minutes)
	$(MAKE) eval EVAL_ARGS='--smoke'

test: test-python test-go test-dashboard ## Everything

test-python: model
	cd agent && uv sync --quiet && uv run ruff check . && uv run ruff format --check . && uv run mypy && uv run pytest -q
	cd demo-shop && uv sync --quiet && uv run ruff check . && uv run pytest -q

test-go:
	cd probe && go vet ./... && go test -race -cover ./...

test-dashboard:
	cd dashboard && npm ci --silent && npm run lint && npm run build

logs: context ## Tail api + worker logs
	kubectl -n opspilot logs -f --prefix --tail=50 -l 'app in (opspilot-api,opspilot-worker)'

port-forward: context ## Prometheus 9090 / Alertmanager 9093 to localhost (debug)
	@echo "Prometheus http://localhost:9090  Alertmanager http://localhost:9093 (Ctrl-C to stop)"
	@kubectl -n monitoring port-forward svc/kube-prometheus-stack-prometheus 9090:9090 & \
	kubectl -n monitoring port-forward svc/kube-prometheus-stack-alertmanager 9093:9093; kill %1
