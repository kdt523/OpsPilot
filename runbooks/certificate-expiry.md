# TLS certificate expired or not trusted

## Symptoms
- Logs contain `x509: certificate has expired or is not yet valid`, `CERTIFICATE_VERIFY_FAILED`, `certificate signed by unknown authority` or `tls: handshake failure`.
- Calls over HTTPS fail, while plain TCP connections to the same port succeed.
- Many clients fail at the same moment, and nothing was deployed.

## Checks
1. `get_pod_logs` of the calling service: copy the exact x509 error and the host name.
2. `probe_network` with `kind=tcp` to the target: a successful connection shows that network and process are fine, and that only TLS fails.
3. `get_events` for the namespace: cert-manager reports `Failed to renew`, `OrderFailed` or `challenge failed`.
4. `get_rollout_history`: usually no change close to the start of the incident. That is a hint in itself.

## Likely causes
- The certificate reached its end date because automatic renewal failed some time ago.
- Renewal worked, but the process still holds the old certificate in memory.
- The clock of the node is wrong (`not yet valid`).
- A private certificate authority is missing from the trust store of a new image.

## Fix
If the certificate was renewed and the server only has to load it again, propose `rollout_restart` of the server. If a new image lost the trust store, propose `rollout_undo`. Otherwise propose no action.

## Rollback / escalation
Escalate with the host name and the expiry date. Issuing certificates and editing Secrets is up to a person. Use category `unknown` unless a recent rollout is the cause.
