# Service name does not resolve (DNS failure)

## Symptoms
- Logs contain `no such host`, `Name or service not known`, `Temporary failure in name resolution`, `getaddrinfo failed` or `NXDOMAIN`.
- One service returns `502` or `upstream error target=orders`, while the target itself is healthy and reports no errors.
- Often starts right after a change of a URL or host name in the environment.

## Checks
1. `get_pod_logs` of the calling service: copy the exact host name that failed.
2. `probe_network` with `kind=dns` for that name, and again for the name you expect. If only the expected name resolves, the configured name is wrong.
3. `get_rollout_history` of the caller: `env_names_changed` containing something like `ORDERS_URL` means the address was edited.
4. `list_pods` for the target deployment: ready pods mean that the dependency itself is fine.

## Likely causes
- A typo in the service name (`order` instead of `orders`) or a wrong namespace suffix.
- The Service was renamed or deleted.
- CoreDNS is not working. Then every name fails, in every service, not just one.

## Fix
When a recent revision of the caller changed the address, propose `rollout_undo` of the calling deployment, not of the target. Use category `dns_or_network`.

## Rollback / escalation
Escalate when no name resolves at all, because cluster DNS is outside what OpsPilot may change. Also escalate when the Service object is missing: OpsPilot does not create objects.
