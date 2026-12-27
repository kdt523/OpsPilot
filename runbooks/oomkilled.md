# Container killed for exceeding its memory limit (OOMKilled)

## Symptoms
- `last_terminated` shows reason `OOMKilled` and exit code 137.
- The container restarts and may reach `CrashLoopBackOff`; the log simply stops, without an error message.
- Memory use climbs to the limit before each restart.

## Checks
1. `list_pods`: confirm container terminated reason `OOMKilled` in `last_terminated`.
2. `get_rollout_history`: `resources_changed: true` in the newest revision means that someone changed the limits. Compare the memory limit with the previous revision.
3. `query_metrics` with template `memory_vs_limit`: values close to 1.0 mean the container is at its limit.
4. `get_node_conditions`: rule out `MemoryPressure`. That leads to eviction (`Evicted`), not to `OOMKilled`.

## Likely causes
- The memory limit was lowered below what the process needs. It is then killed at startup or soon after.
- A new version uses more memory, or leaks it.
- More traffic or larger requests than the limit was sized for.

## Fix
If the limit or the image changed in a recent revision, propose `rollout_undo` to the revision that ran without being killed. If nothing changed and memory grows slowly over hours, it is a leak: a `rollout_restart` buys time, and a person has to fix the code or raise the limit. Use category `oom`, also when a rollout lowered the limit.

## Rollback / escalation
Escalate when the previous revision is killed as well, because then the limit is too small for the current load. OpsPilot cannot change limits directly. Include the current limit and the highest usage you measured.
