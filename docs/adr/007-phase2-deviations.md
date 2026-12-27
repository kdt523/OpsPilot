# ADR 007: Where Phase 2 deviates from the spec, and why

Status: accepted

| Spec | Implemented | Reason |
| --- | --- | --- |
| Migration Job is a `pre-install` hook (SPEC 10) | `post-install,pre-upgrade`; the worker waits for the schema | Postgres is in the same chart, so it does not exist before the install |
| Consumer groups start at `$` (DATA_MODEL 5) | Start at `0` | Alerts queued before the first worker started would never be read |
| Lock held → XACK and skip (F3) | Reclaimed messages stay pending instead | The holder may be a crashed pod whose lock lives 15 min; an XACK would lose the incident. A restarted container (same pod name) takes its own lock over at once |
| XLEN is the queue depth (SPEC 6.12) | Messages are deleted after XACK | XACK alone never shrinks a stream |
| `tool_result_message(call, result)` (SPEC 6.6) | `tool_results_message(results)` | Gemini wants all function responses of a turn in one message |
| `parameters_json_schema` if available (SPEC 6.6) | `parameters` (`types.Schema`) | F6 requires `nullable: true`, which is OpenAPI, not JSON Schema |
| Rollout diff has env names added/removed (DATA_MODEL 6.4) | Adds `env_names_changed`, `resources`, `probes` | A changed `ORDERS_URL` would otherwise look like "no change". Values are never shown |
| `PodNotHealthy` groups by raw `reason` (SPEC 6.2) | ErrImagePull is relabelled ImagePullBackOff | Seen on k3d: the reasons alternate, so each flip restarted the 1m timer and changed the fingerprint |
| All `namespace="demo"` alerts go to OpsPilot (SPEC 6.2) | Only severity warning and critical | The chart's built-in InfoInhibitor and CPUThrottlingHigh would start investigations |
| System prompt lists category names only (SPEC 6.7) | Each category has a one-line definition | See docs/eval-notes.md |
| 8 requests per minute | 5 | Free-tier limit Google reports for gemini-3.6-flash (also 20 per day) |
| – | Retry-After above 8 s goes straight to the fallback model | An investigation has 120 s in total |

Proposed actions are stored with `risk='denied'` until the policy engine exists (Phase 4), so nothing
recorded now can look approved. Until then such incidents stay `diagnosed`, which keeps their
fingerprint deduplicated.
