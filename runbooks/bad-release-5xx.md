# New release returns errors (5xx after a rollout)

## Symptoms
- The alert `HighErrorRate` fires, and the share of `5xx` responses jumped within minutes of a rollout.
- Pods are `Running` and ready, with no restarts. The process works but answers some requests with `500 Internal Server Error`.
- Logs show failed requests, for example `GET /orders 500`, or `simulated failure` and exceptions inside request handlers.
- Callers of the broken service report `502` and `upstream error` as a consequence.

## Checks
1. `query_metrics` with template `error_rate` for all services: the service deepest in the call chain with errors of its own is the suspect.
2. `query_metrics` with template `upstream_errors`: shows which dependency the callers fail on.
3. `get_rollout_history` of the suspect: a new image a few minutes before the errors began is strong evidence.
4. `get_pod_logs` of the suspect: look for its own errors, not only failures of its dependencies.

## Likely causes
- A bug in the new version.
- The new version is not compatible with the current data or with another service.
- If the log says `connection refused` or `no such host`, the cause is a dependency or a name, not this release.

## Fix
Propose `rollout_undo` of the deployment that received the new image, back to the previous revision. Use category `bad_deploy`. Restarting does not remove a bug.

## Rollback / escalation
Escalate when the errors started without any rollout, or when the errors continue on the previous revision. If a database migration came with the release, say so: rolling back the code alone may not be enough.
