# Pods stay Pending because they cannot be scheduled

## Symptoms
- A pod is `Pending`, has no node, and has no container status at all.
- Events: `FailedScheduling`, `0/1 nodes are available: 1 Insufficient cpu`, `Insufficient memory`, `didn't match Pod's node affinity/selector`, `had untolerated taint`.

## Checks
1. `list_pods`: the `unschedulable` text explains why the scheduler refused the pod. A pod that waits with `ImagePullBackOff` is also `Pending`, but it has a node; use the image pull runbook for that.
2. `get_node_conditions`: compare requested with allocatable CPU and memory.
3. `get_rollout_history` and `describe_deployment`: did the requests or the replica count go up?

## Likely causes
- The requests of the new revision are larger than what is free on any node.
- The deployment was scaled beyond the capacity of the cluster.
- A node selector, an affinity rule or a taint excludes every node.
- A volume cannot be attached: the event mentions `volume node affinity conflict`.

## Fix
If a recent revision raised the requests, propose `rollout_undo`. If the replica count was raised too far, propose `scale` back to the number that ran before. Use category `resource_throttling` when CPU requests are the problem; otherwise use `unknown` and describe the event.

## Rollback / escalation
Escalate when the cluster is simply full. OpsPilot cannot add nodes. Report how much CPU or memory the pod asks for and how much is free.
