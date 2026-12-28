# Architecture

<!-- docs/img/architecture.png is this first diagram, rendered for places without Mermaid. -->

OpsPilot turns a Prometheus alert into a diagnosis and, where the rules allow it, a verified fix.
The LLM proposes, a deterministic policy decides, and Kubernetes RBAC enforces.

```mermaid
flowchart LR
  subgraph demo["namespace demo"]
    shop["demo shop<br/>gateway · orders · inventory"]
  end
  subgraph mon["namespace monitoring"]
    prom["Prometheus"] --> am["Alertmanager"]
    graf["Grafana"]
  end
  subgraph ops["namespace opspilot"]
    api["api<br/>webhook, REST"]
    dash["dashboard"]
    redis[("Redis<br/>streams")]
    worker["worker<br/>LLM loop, policy, executor"]
    probe["probe (Go)<br/>DNS, TCP, HTTP"]
    bot["slackbot<br/>optional"]
    pg[("Postgres<br/>+ pgvector")]
  end
  user(("engineer"))
  llm["Gemini API"]
  gh["GitHub issues<br/>optional"]
  k8s["Kubernetes API"]

  shop -- metrics --> prom
  am -- "alert + token" --> api
  api -- "incident id" --> redis --> worker
  api --- pg
  worker --- pg
  worker -- "read tools" --> prom
  worker -- "read; patch only demo" --> k8s --> shop
  worker --> probe -- "checks" --> shop
  worker <-- "tool calls" --> llm
  worker --> gh
  user --> dash --> api
  user -- "approve / reject" --> bot --> redis
```

## Life of an incident

```mermaid
stateDiagram-v2
  [*] --> received: alert or manual trigger
  received --> investigating: worker claims it
  investigating --> diagnosed: submit_diagnosis
  diagnosed --> remediating: every action is "auto"
  diagnosed --> awaiting_approval: an action needs a human
  awaiting_approval --> remediating: approved
  remediating --> verifying: executed
  verifying --> resolved: healthy and the alert has cleared
  investigating --> escalated: low confidence, limits, errors
  diagnosed --> escalated: no action, or denied by the policy
  awaiting_approval --> escalated: rejected or expired
  verifying --> escalated: not healthy in time
```

1. **Intake.** Alertmanager posts to the api with a bearer token. The api drops alerts outside the
   target namespaces, merges repeats of the same alert, stores the incident and queues its id.
2. **Investigation.** The worker gives the model the alert and nine read-only tools: pods, logs,
   events, deployment details, rollout history, node conditions, metrics, runbook search and the network
   probe. Limits on steps, time and tokens end every investigation.
3. **Diagnosis.** The model has to finish with a structured `submit_diagnosis`: category, root cause,
   evidence, confidence and proposed actions. Below the confidence threshold a human takes over.
4. **Policy.** `actions/policy.yaml` classifies each action as `auto`, `approval` or `denied`. The first
   matching rule wins, and no match means denied. The target revision of a rollback is fixed here, so a
   human approves a revision number and not "the previous one".
5. **Approval.** In the dashboard or in Slack. It expires after 30 minutes.
6. **Execution.** Restart, rollback or scale, as JSON patches that fail if the deployment has changed
   since the investigation.
7. **Verification.** The deployment has to be healthy and the alert gone. Otherwise the incident is
   escalated. The result goes to a GitHub issue, if configured.

Every model call, tool call, decision and status change is a row in `agent_steps`. The dashboard shows
exactly this trail.

## Components

| Part | Code | Job |
| --- | --- | --- |
| api | `agent/app/main_api.py`, `api/` | Webhook, REST API. Has no Kubernetes permissions. |
| worker | `agent/app/main_worker.py`, `agent/`, `actions/` | Investigates, applies the policy, executes, verifies. |
| slackbot | `agent/app/main_slackbot.py` | Approve and reject buttons over Socket Mode; no inbound port. |
| probe | `probe/` | DNS, TCP and HTTP checks from inside the cluster, limited to the target namespaces. |
| dashboard | `dashboard/` | React app on nginx. Only talks to the api. |
| Postgres | `agent/alembic/` | Incidents, steps, actions, eval runs, runbook embeddings (pgvector). |
| Redis | `agent/app/queue.py` | Streams for incidents and approved actions, LLM rate limits and daily cap. |
| chaos, eval | `chaos/`, `eval/` | Nine injectable faults, and the harness that scores the agent on them. |

## What happens when something breaks

| Failure | Result |
| --- | --- |
| Worker dies in the middle of an investigation | Another worker claims the message after five minutes and starts over. |
| Worker dies while executing | The action is not repeated. The incident is escalated. |
| Redis restarts after an approval | The decision is in Postgres; housekeeping queues it again. |
| Postgres or Redis is down | The webhook answers 503 and Alertmanager retries. |
| Primary model is rate-limited or down | A circuit breaker switches to the fallback model. If that one refuses too, OpsPilot waits once, for 60 s at most, then hands over to a human. |
| Daily LLM budget is used up | Incidents are escalated instead of waiting. |
| Two alerts for one fault | For five minutes after a restart or rollback, other incidents on that deployment only check whether it worked. An action also names the revision it was meant for and does nothing on another one. |
| A rollback to the version that was just repaired | Refused. A revision whose rollback resolved an incident is never a target again. |

## Safety layers

1. **Read-only tools.** The model cannot call anything that changes the cluster.
2. **Redaction.** Tool output is untrusted. Tokens, passwords and connection strings are removed, and
   environment variable values are never read out.
3. **Policy.** Plain code and YAML. It ignores what the model says about urgency or permission.
4. **RBAC.** The worker may patch deployments in the target namespaces and nothing else: no Secrets, no
   deletes, no other namespaces.
5. **Network policies.** Default deny. The probe can only reach the target namespaces.
6. **One path.** Only `actions/flow.py` may import the executor; a test enforces it.

Design decisions and their reasons are in [`adr/`](adr/).
