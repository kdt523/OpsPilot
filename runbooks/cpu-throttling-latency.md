# High latency from CPU throttling

## Symptoms
- The alert `HighLatencyP99` fires: responses are slow, but few of them fail.
- Pods are ready with no restarts, and the logs show requests that take much longer than usual.
- Callers may see timeouts such as `context deadline exceeded` or `ReadTimeout`.

## Checks
1. `query_metrics` with template `latency_p99`: which service is slow by itself, and which only waits for another?
2. `query_metrics` with template `cpu_throttling`: a value above roughly 0.25 means that the container is stopped in a quarter of its scheduling periods because it used up its CPU limit.
3. `get_rollout_history`: `resources_changed: true` means that the limit was changed. Compare the CPU limits of both revisions.
4. `get_node_conditions`: rule out a node that is short of CPU.

## Likely causes
- The CPU limit was lowered, for example from `500m` to `50m`.
- Traffic or the cost of a request grew beyond the limit.
- A new version does more work per request.

## Fix
If a recent revision lowered the limit, propose `rollout_undo` to the revision before it. If the limit did not change and the load grew, propose `scale` to add a replica, at most 5. Use category `resource_throttling`.

## Rollback / escalation
Escalate when the limit was lowered on purpose, or when throttling is low while latency is high. The time is then spent somewhere else, such as a slow database or a slow dependency.
