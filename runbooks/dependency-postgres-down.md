# Postgres dependency is down

## Symptoms
- The service that uses the database logs `could not connect to server`, `connection refused` on port 5432, `the database system is starting up`, `the database system is shutting down` or `too many clients already`.
- Requests that need the database return `500`. Health checks that do not touch the database still pass.
- A service that checks the database at startup may enter `CrashLoopBackOff`.

## Checks
1. `get_pod_logs` of the failing service: tell "refused" (nothing listening) from "too many clients" and from an authentication error.
2. `list_pods` for the Postgres deployment: is there a pod, is it ready, did it restart?
3. `get_pod_logs` of the Postgres pod: look for `PANIC`, `No space left on device` or recovery messages.
4. `probe_network` with `kind=tcp` and port 5432.

## Likely causes
- The deployment was scaled to zero replicas.
- The pod restarted and is still in crash recovery. This passes within a minute or two.
- The volume is full.
- The connection limit is exhausted by a client that does not release connections.

## Fix
If the desired replica count is 0, propose `scale` of the Postgres deployment to 1. Never scale Postgres above 1: a second pod would open the same data. If it is recovering, wait and propose no action. Use category `dependency_down`.

## Rollback / escalation
Escalate at once for `PANIC`, corrupted data or a full disk. Those need a person, and a restart can make them worse.
