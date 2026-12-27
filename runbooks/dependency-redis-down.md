# Redis dependency is down

## Symptoms
- The service that uses Redis logs `Error 111 connecting to redis-demo:6379. Connection refused`, `redis.exceptions.ConnectionError` or `Connection reset by peer`.
- It answers with `500`, and its callers return `502`.
- The deployment of the service itself did not change.

## Checks
1. `get_pod_logs` of the failing service: find the host and port it cannot reach.
2. `list_pods` for the Redis deployment: no pods at all means it was scaled to zero.
3. `describe_deployment` of Redis: `desired: 0` confirms it. Desired 1 with 0 ready means that it is crashing or cannot be scheduled.
4. `probe_network` with `kind=tcp` and port 6379: `connection refused` or a timeout while the name still resolves means that nothing is listening.

## Likely causes
- Redis was scaled to zero replicas, by hand or by a cost-saving job.
- The Redis pod is failing: see `OOMKilled` or image pull problems.
- A NetworkPolicy blocks the traffic. Redis itself is ready then, yet the probe cannot connect.

## Fix
If the desired replica count is 0, propose `scale` of the Redis deployment to 1. The action targets Redis, not the service that raised the alert. Do not restart or roll back the caller; it recovers as soon as Redis answers. Use category `dependency_down`.

## Rollback / escalation
Escalate when Redis is running but refuses connections, or when it lost data that has to be restored.
