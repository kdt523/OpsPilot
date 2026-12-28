# Rolling back a deployment

## Symptoms
Use this when an investigation shows that a recent rollout caused the problem: a wrong image, a missing or wrong setting, a wrong probe, or limits that are too low.

## Checks
1. `get_rollout_history`: note the current revision, when it was created and what changed. The change has to come before the first symptom.
2. Make sure that the revision you go back to was healthy. Pods of the old ReplicaSet that are still ready prove it.
3. Look one revision further back when there were several rollouts in a row. The previous revision may be broken as well.
4. Check that no other person or incident has already rolled back: a revision created after the alert started is a sign of that.

## Likely causes
Typical changes that a rollback repairs: `images`, `env_names_removed`, `env_names_changed`, `resources_changed` and `probes_changed`.

## Fix
Propose `rollout_undo` for the deployment that changed. Leave `to_revision` empty to go back to the newest revision that is not known to be broken, or set it when you have seen that an older one is the last good one. Kubernetes copies the old pod template into a new revision, so the revision number goes up, not down. A rollback replaces pods gradually, and the old ones keep serving until the new ones are ready.

## Rollback / escalation
A rollback restores the pod template only. It does not restore the replica count, ConfigMaps, Secrets or database schemas. Escalate when one of those changed, when there is no older revision, or when the rollback did not clear the alert. Never try a second automatic remediation.
