# OpsPilot

AI incident-response agents for Kubernetes: alert in, diagnosis + policy-gated remediation out.

> Status: Phase 2 (agent core). Alerts are investigated and diagnosed; remediation, Slack and GitHub
> arrive in Phase 4. See `SPEC.md` §14 for the phase plan.

## Windows + WSL2 setup

1. `wsl --install -d Ubuntu-24.04`
2. Create `C:\Users\<you>\.wslconfig`:
   ```ini
   [wsl2]
   memory=8GB
   processors=4
   swap=4GB
   ```
   then `wsl --shutdown` and reopen Ubuntu.
3. Install Docker Desktop with the WSL 2 engine and WSL integration for Ubuntu-24.04.
4. In WSL: `sudo apt update && sudo apt install -y make git curl jq unzip build-essential`, then install
   kubectl, helm, k3d, Go 1.22+, uv, Node 20 (nvm), Terraform and AWS CLI v2.
5. Clone into the WSL filesystem (`~/code/opspilot`), never `/mnt/c`.
6. Run Claude Code inside WSL from the repo root.

## Quickstart

```bash
make tools-check
make test
```

Copy `.env.example` to `.env` and fill in `OPSPILOT_GEMINI_API_KEY` and `OPSPILOT_WEBHOOK_TOKEN`.

## Phase 1: cluster, demo shop, monitoring

```bash
make cluster-up monitoring images demo-shop
make chaos SCENARIO=bad-image-tag   # PodNotHealthy fires within ~3 min
make reset                          # back to baseline
```

Grafana: http://localhost:8080/grafana (user `admin`; password in secret `monitoring/grafana-admin`,
or `GRAFANA_ADMIN_PASSWORD` from `.env`).

Native Windows note: if `kubectl` cannot reach the cluster via `host.docker.internal`, run
`kubectl config set-cluster k3d-opspilot --server=https://127.0.0.1:<port>` (port from `docker ps`).

## Phase 2: agent core

Put `OPSPILOT_GEMINI_API_KEY` and `OPSPILOT_WEBHOOK_TOKEN` in `.env`, then:

```bash
make up                              # cluster, monitoring, images, secrets, demo shop, OpsPilot
make chaos SCENARIO=bad-image-tag    # incident appears within ~2 min
make logs                            # follow the investigation
curl -s localhost:8080/api/incidents | jq '.items[0]'
make reset
```

Gemini's free tier allows about 20 `gemini-3.6-flash` requests a day, roughly four investigations;
after that the fallback model answers. One fault can open several incidents, because `PodNotHealthy` and `DeploymentReplicasUnavailable` are
separate alerts. After `make reset`, wait about two minutes before the next scenario; otherwise a late
alert from the first fault is investigated against the second one.

API docs: http://localhost:8080/api/docs. The full trace of the newest incident:

```bash
kubectl -n opspilot exec -i postgres-0 -- psql -U opspilot opspilot <<'SQL'
SELECT status, category, confidence, root_cause, escalation_reason, total_llm_calls, total_tokens
FROM incidents ORDER BY received_at DESC LIMIT 1;
SELECT step_no, kind, tool, ok, latency_ms, left(result_excerpt, 100) AS result
FROM agent_steps
WHERE incident_id = (SELECT id FROM incidents ORDER BY received_at DESC LIMIT 1)
ORDER BY step_no;
SQL
```

`make test` needs Docker: the integration tests start Postgres and Redis containers.
