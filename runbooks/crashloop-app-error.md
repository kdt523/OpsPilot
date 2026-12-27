# Container crashes because of an application error

## Symptoms
- `CrashLoopBackOff` with rising restarts, and logs that show a stack trace, `panic:`, `Traceback (most recent call last)`, `Segmentation fault` or an unhandled exception.
- The exit code is 1, 2, 134 (abort) or 139 (segmentation fault).
- The crash may come after some minutes of work rather than at once.

## Checks
1. `get_pod_logs` with `previous=true`: read the last error before the exit.
2. `list_pods`: check `last_terminated`. The reason `OOMKilled` or exit code 137 points to memory instead, see the OOMKilled runbook.
3. `get_rollout_history`: did the image change shortly before the first crash?
4. `query_metrics` with template `restarts` to see when the restarts began.

## Likely causes
- A bug in the new version, when the crash started with a new image.
- A dependency that the process requires at startup is not reachable (`connection refused`, `no such host`).
- Bad input or a corrupt record that crashes every worker that reads it.
- A liveness probe that kills a slow but healthy process. Events then say `Liveness probe failed`.

## Fix
When a new image introduced the crash, propose `rollout_undo` and use category `bad_deploy`. When nothing changed recently and the error looks transient, propose `rollout_restart`. When the log blames a missing setting, use the missing configuration runbook.

## Rollback / escalation
Escalate with the stack trace when the previous revision crashes too, or when the crash depends on data. Do not restart repeatedly: every restart hides the first error a little deeper.
