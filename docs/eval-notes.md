# Eval notes

Every change to the prompt or tool outputs, with what was measured.

## 2026-12-28: define the categories in the system prompt

- Seen: a live `missing-config` run ended as `bad_deploy`, with the right root cause (`DATABASE_URL`
  removed) and the right fix. The prompt named the categories without saying what they mean.
- Change: one line per category, and "what is broken, not that a rollout triggered it".
- Measured: same evidence from the live fault, forced `submit_diagnosis`, gemini-3.5-flash-lite,
  6 calls per prompt. `crashloop_config`: 5/6 before, 6/6 after. Too few runs to be conclusive; the
  Phase 5 eval has to confirm it.
