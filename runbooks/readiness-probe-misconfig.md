# Readiness probe checks the wrong thing

## Symptoms
- New pods are `Running` but never become ready, so the rollout does not finish.
- Events: `Readiness probe failed: HTTP probe failed with statuscode: 404`, or `connect: connection refused` for a wrong port.
- The application log looks healthy: it started, listens, and answers the probe path with 404.
- The alert is `DeploymentReplicasUnavailable`. Old pods keep serving, so users may not notice anything.

## Checks
1. `list_pods`: a pod in state running, not ready, with no restarts.
2. `get_events`: read the probe failure and its status code.
3. `get_rollout_history`: `probes_changed: true` in the newest revision. Compare the probe path and port with the previous revision.
4. `probe_network` with `kind=http`: does the previous path still answer with 200?

## Likely causes
- The probe path or port was changed by mistake, such as `/healthzz` instead of `/healthz`.
- The application moved its health endpoint and the manifest was not updated.
- The probe timeout is too short for a slow start. The failure is then `context deadline exceeded`, not 404.

## Fix
Propose `rollout_undo` to the revision whose pods became ready. Use category `probe_misconfig`, because the application itself works. A restart runs the same wrong probe again.

## Rollback / escalation
Escalate when the probe is right and the application really is not ready, for example because it waits for a dependency. A failing liveness probe is more urgent, because it also restarts the container.
