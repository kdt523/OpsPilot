# 008: How remediation differs from the spec

Status: accepted (Phase 4)

The spec describes what the executor does. These decisions make it safe when several alerts,
workers or people act at once.

| Decision | Why |
| --- | --- |
| Rollbacks are JSON patches, not strategic merge patches. | A merge patch merges lists by name: an environment variable that only the broken revision has would survive the rollback. `kubectl rollout undo` replaces the template for the same reason. The patch also carries a `test` on the revision annotation, so it fails instead of overwriting a rollout that started in between. |
| Each rollback stores the revision the investigation started from (`actions.args.from_revision`). If the deployment has moved on, the action is a no-op. | One fault can raise two alerts and so two investigations. "Previous revision" is relative: the second rollback would bring the broken version back. |
| `POST /api/actions/{id}/decision` arrives in Phase 4 instead of Phase 7. | Slack is optional. Without this endpoint nobody could approve anything on an installation without Slack. |
| Decisions live in `actions/approvals.py`, shared by api, Slack bot and housekeeping. | The three must agree on what "already decided" means. The module cannot execute anything, and only `flow.py` imports the executor (checked by a test). |
| Housekeeping resumes incidents whose actions are all decided. A reclaimed message restarts an interrupted verification. | The decision is written to Postgres first and to Redis second. A crash or Redis restart between the two must not lose an approval. An interrupted *execution* is not repeated; it is escalated as `stuck`. |
| Eval mode (`OPSPILOT_AUTO_APPROVE`) does not create GitHub issues or Slack messages. | A full eval would open 27 issues. |
| The probe turns `orders.demo` into the absolute name `orders.demo.svc.cluster.local.`, and its egress is limited to the target namespaces. | The allowlist pattern of the spec also matches `google.com`, because it looks like `service.namespace`. |
| The probe exports its two metrics without the Prometheus client library. | It keeps the binary free of dependencies. |

## Added after the first eval round (Phase 5)

| Decision | Why |
| --- | --- |
| Cooldown: within five minutes of a restart or rollback, other incidents on that deployment only verify. | One fault raises several alerts. The late ones are investigated on old evidence, and twice in the first eval round they undid the repair. The cooldown ends early when the deployment is changed again: that is a new fault. Checking instead of escalating keeps the second incident from asking a human about something that is already fixed. |
| A revision whose rollback resolved an incident is known to be bad and is never a target. If the model names one, the newest other revision is used, and the reason says so. | After a repair, "the previous revision" is the broken one. Rollbacks of incidents that were *not* resolved do not count, so a mistaken rollback can be undone. |
| The target revision is resolved before the approval, and a revision that is gone fails the action. | The spec falls back to the previous revision silently. Then something else runs than what was approved. |
