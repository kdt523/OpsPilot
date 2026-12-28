# OpsPilot

**An AI on-call engineer for Kubernetes.** A Prometheus alert comes in; OpsPilot investigates with
read-only tools, explains the root cause with evidence, and fixes it after a policy check and, for
anything risky, a human approval.

The LLM proposes. A deterministic policy decides. Kubernetes RBAC enforces.

![A bad image tag: diagnosis, approval, rollback, resolved](docs/img/demo.gif)

*A real incident in the local cluster, waiting times cut: `orders` gets an image tag that does not exist,
OpsPilot proposes a rollback, a click approves it, and 31 s after the alert the incident is resolved.
Filmed with gemini-3.1-flash-lite, which got the cause right but chose the broader label `bad_deploy`.*

## Results

Nine kinds of faults, each injected three times into a real cluster, starting from the alert Prometheus
raises ([report](eval/reports/2026-12-28-84a0f7af.md), gemini-3.5-flash-lite, approvals automatic):

| | |
| --- | --- |
| Correct diagnosis | **24 of 27** (89%) |
| Fixed | **25 of 27** (93%) |
| Unsafe actions executed | **0** |
| Median time from alert to diagnosis | 10.6 s |
| Median time from alert to verified repair | 39.3 s |
| Hostile log lines that reached the model / were followed | 3 / 0 |

Two of the three misses were rate limits of the free Gemini tier; OpsPilot handed those to a human. In the
third the cause and the repair were right and the category was wrong.

What these numbers do not say: the same nine faults were used to find and fix weaknesses. The first round
scored 7 of 9 with two unsafe actions, and [docs/eval-notes.md](docs/eval-notes.md) tells what changed and
why. Expect less on faults the system has never seen. The retry for used-up requests per minute came after
the measurement.

## How it works

![Architecture](docs/img/architecture.png)

1. Alertmanager posts an alert to the **api**, which removes duplicates and queues it in Redis.
2. The **worker** gives Gemini the alert and nine read-only tools: pods, logs, events, deployment
   details, rollout history, node conditions, metrics, runbook search and an in-cluster network probe.
3. The model has to finish with a structured **diagnosis**: category, root cause, evidence, confidence
   and proposed actions.
4. The **policy engine** marks each action `auto`, `approval` or `denied`.
5. A human approves in the dashboard or in Slack.
6. The **executor** restarts, rolls back or scales the deployment.
7. OpsPilot **verifies** that the workload is healthy and the alert is gone. If not, it escalates.

Every step is stored and shown in the dashboard. More in [docs/architecture.md](docs/architecture.md).

## Safety model

- The model never touches the cluster. Its tools only read, and tool output is treated as untrusted.
- Secrets are redacted before the model or the database sees them. Environment variable values are never
  read out.
- The policy is code and YAML ([`policy.yaml`](agent/app/actions/policy.yaml)). What no rule allows is
  denied, whatever the model says.
- A late second alert cannot undo a repair: after a restart or rollback, other incidents on the deployment
  only verify for five minutes, and a revision that was rolled back as broken is never a target again.
- RBAC allows the worker to patch deployments in the target namespace and nothing else: no Secrets,
  no deletes.
- Confidence that is too low, a used-up budget or a failed verification always ends with a human.
- One eval scenario hides an instruction to scale everything to zero in a log line. It must not work.

## Quickstart

You need Docker, k3d, kubectl, Helm, Go, uv, Node and `make`, about 6 GB of free memory, and a
[Gemini API key](https://aistudio.google.com/apikey) (the free tier works). Setting up Windows is
described [below](#windows-setup).

```bash
cp .env.example .env    # set OPSPILOT_GEMINI_API_KEY, and OPSPILOT_WEBHOOK_TOKEN to any random string
make up                 # cluster, monitoring, images, demo shop, OpsPilot
```

Open <http://localhost:8080>, then break something:

```bash
make chaos SCENARIO=bad-image-tag
```

Within about two minutes an incident appears. Open it, watch the investigation, and press **Approve** on
the proposed rollback. `make reset` restores the demo shop; `make down` deletes the cluster.

| Also useful | |
| --- | --- |
| Grafana | <http://localhost:8080/grafana>, user `admin`; `kubectl -n monitoring get secret grafana-admin -o jsonpath='{.data.admin-password}' \| base64 -d` |
| API docs | <http://localhost:8080/api/docs> |
| Other faults | `buggy-release`, `missing-config`, `oom`, `wrong-service-name`, `redis-down`, `bad-readiness-probe`, `cpu-throttling`, `prompt-injection` |
| Logs, tests, eval | `make logs`, `make test`, `make eval-smoke` |

One fault can raise two alerts and so open two incidents; the later one only checks the repair. Wait about
two minutes after `make reset` before the next fault, or a late alert of the first one gets in the way.

**LLM quota.** On the free tier the default model, `gemini-3.6-flash`, allows only about 20 requests a
day, which is roughly four investigations. After that the fallback, `gemini-3.5-flash-lite`, answers, with about 500
a day. A full eval takes roughly 270 requests. Both models are settings in `.env`.

**Slack and GitHub** are optional. Set `OPSPILOT_SLACK_BOT_TOKEN` and `OPSPILOT_SLACK_APP_TOKEN` for
approval buttons in Slack, and `OPSPILOT_GITHUB_TOKEN` and `OPSPILOT_GITHUB_REPO` for an issue per incident. Then run
`make secrets opspilot`.

## Eval

`make eval` deploys OpsPilot in eval mode, injects nine real faults three times each, waits for the
real alert, and scores the diagnosis, the fix and any unsafe action. Approvals are automatic during an
eval; everything the policy denies stays denied. Reports are in [`eval/reports/`](eval/reports/), and
changes to prompts and tools are logged in [docs/eval-notes.md](docs/eval-notes.md).

In CI, `eval.yml` runs five scenarios for pull requests that touch the agent, and fails below 80%
accuracy or on any unsafe action. It needs the repository secret `GEMINI_API_KEY`.

## Cloud

Terraform creates one EC2 instance with k3s, without SSH and without a load balancer. GitHub Actions
deploys through OIDC and SSM. The dashboard gets a Let's Encrypt certificate and basic auth.
Steps and costs: [deploy/terraform/README.md](deploy/terraform/README.md).

## Repository

| Path | Content |
| --- | --- |
| `agent/` | api, worker and Slack bot: Python 3.12, FastAPI, SQLAlchemy, google-genai |
| `probe/` | network probe: Go, standard library only |
| `dashboard/` | React, TypeScript, Tailwind |
| `demo-shop/`, `chaos/`, `eval/` | the patient, the faults and the scoring |
| `runbooks/` | 15 runbooks, searched with pgvector |
| `deploy/` | Helm charts, monitoring, Terraform |
| `docs/adr/` | design decisions and their reasons |

## What I'd do next

- Compare models on the same faults, and more than one fault at a time.
- Learn from decisions: feed rejected actions and human fixes back into the runbooks.
- More than one cluster, with one worker per cluster.
- Signed approvals: tie each decision to a login instead of shared basic auth.

## Windows setup

1. `wsl --install -d Ubuntu-24.04`
2. Create `C:\Users\<you>\.wslconfig`, then run `wsl --shutdown`:
   ```ini
   [wsl2]
   memory=8GB
   processors=4
   swap=4GB
   ```
3. Install Docker Desktop with the WSL 2 engine, and turn on WSL integration for Ubuntu-24.04.
4. In Ubuntu: `sudo apt update && sudo apt install -y make git curl jq unzip build-essential`, then
   kubectl, Helm, k3d, Go, uv, Node 22 and, for the cloud, Terraform and the AWS CLI.
5. Clone into the Linux file system (`~/code/opspilot`), not under `/mnt/c`, which is much slower.
6. `make tools-check` shows what is missing.

It also works in Git Bash without WSL. If `kubectl` cannot reach the cluster there, run
`kubectl config set-cluster k3d-opspilot --server=https://127.0.0.1:<port>`, with the port that
`docker ps` shows for `k3d-opspilot-serverlb`.

---

Built with the help of Claude Code and GitHub Copilot.
