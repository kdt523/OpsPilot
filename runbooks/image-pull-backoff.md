# Image cannot be pulled (ImagePullBackOff)

## Symptoms
- A pod is `Pending` and its container is waiting with reason `ErrImagePull` or `ImagePullBackOff`.
- Events: `Failed to pull image "…"`, `Back-off pulling image "…"`, `manifest unknown`, `not found`, `pull access denied`, `failed to authorize`.
- The deployment has unavailable replicas, while pods of the previous ReplicaSet usually still serve traffic.

## Checks
1. `list_pods` for the deployment: note the image tag of the pod that is waiting and of any pod that is ready.
2. `get_events` for the deployment: the pull error says whether the tag is missing or access was refused.
3. `get_rollout_history`: did the newest revision change the image?
There are no container logs to read, because the container never started.

## Likely causes
- A typo in the tag, or a tag that was never pushed. This is the usual cause right after a rollout.
- The image was deleted from the registry by a retention rule.
- The registry is private and `imagePullSecrets` is missing or expired.
- The registry is down or rate limiting (`429 Too Many Requests`, `toomanyrequests`).

## Fix
Propose `rollout_undo` to the last revision whose image was pulled successfully. It is safe, because the old pods already run that image. A `rollout_restart` does not help: the same tag fails again. If the image did not change recently, the registry or its credentials are at fault and rolling back changes nothing.

## Rollback / escalation
Escalate when every revision uses the failing image, when the error is about authorization, or when several deployments fail to pull at the same time. Tell the owner which tag is missing so the pipeline can be fixed before the next rollout.
