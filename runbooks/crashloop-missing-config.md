# Container crashes at startup because configuration is missing

## Symptoms
- The container is waiting with reason `CrashLoopBackOff` and restarts keep rising.
- Events: `Back-off restarting failed container`.
- The process exits within seconds with a non-zero exit code, often 1.
- The last log lines name a setting: `FATAL missing required config DATABASE_URL`, `KeyError`, `environment variable not set`, `invalid value for`.
- `CreateContainerConfigError` with `secret "…" not found` or `configmap "…" not found` is the same problem, caught by the kubelet before the process starts.

## Checks
1. `get_pod_logs` with `previous=true` for the restarting pod. If that instance is already gone, read the current one.
2. `get_rollout_history`: look at `env_names_removed`, `env_names_added` and `env_names_changed` in the newest revision.
3. `describe_deployment`: compare the variable names with the one in the log line. Only names are shown, never values.

## Likely causes
- A rollout removed or renamed a required environment variable.
- A referenced Secret or ConfigMap was deleted, or a key inside it was renamed.
- A new version requires a setting that nobody added to the manifest.

## Fix
If a recent revision removed the variable, propose `rollout_undo` to the revision that still had it. A `rollout_restart` starts the same broken pod again. The category is `crashloop_config`, even though a rollout triggered it.

## Rollback / escalation
Escalate when no earlier revision had the setting, or when a Secret or ConfigMap has to be recreated. OpsPilot never edits Secrets or ConfigMaps.
