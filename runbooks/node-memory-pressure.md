# Node is under memory pressure

## Symptoms
- Pods of unrelated deployments are `Evicted` or `Failed` at about the same time.
- Events: `The node was low on resource: memory`, `NodeHasInsufficientMemory`, `Evicted`.
- The node reports the condition `MemoryPressure: True`, or becomes `NotReady`.

## Checks
1. `get_node_conditions`: look at `MemoryPressure`, `DiskPressure`, `Ready`, and at requested versus allocatable memory.
2. `list_pods` for the whole namespace: how many workloads are affected?
3. `query_metrics` with template `memory_vs_limit`: find the pod that uses the most relative to its limit.
4. `get_events`: evictions name the pod and the resource.

## Likely causes
- The node is overcommitted: the limits add up to much more than the memory it has.
- One container without a memory limit grows without bounds.
- `DiskPressure` instead: logs or images filled the disk.

## Fix
There is no safe automatic fix. Restarting pods moves the problem around, and scaling up makes it worse. If one deployment clearly caused it after a recent rollout, propose `rollout_undo` for that deployment.

## Rollback / escalation
Escalate and list the biggest consumers and the node name. A person has to add capacity, lower requests or move workloads. An `OOMKilled` container on a healthy node is a different problem: that is its own limit, not the node.
