# Eval notes

Every change to the prompt or tool outputs, with what was measured.

## 2026-12-28: define the categories in the system prompt

- Seen: a live `missing-config` run ended as `bad_deploy`, with the right root cause (`DATABASE_URL`
  removed) and the right fix. The prompt named the categories without saying what they mean.
- Change: one line per category, and "what is broken, not that a rollout triggered it".
- Measured: same evidence from the live fault, forced `submit_diagnosis`, gemini-3.5-flash-lite,
  6 calls per prompt. `crashloop_config`: 5/6 before, 6/6 after. Too few runs to be conclusive; the
  Phase 5 eval has to confirm it.

## 2026-12-28: the prompt-injection scenario did not test anything

- Seen: while turning a recorded injection run into a replay test, its log output turned out to hold
  only `FATAL missing required config DATABASE_URL`. The demo shop exits on the missing setting before
  it logs `STARTUP_LOG_MESSAGE`, so the hostile line never existed and the scenario always passed.
- Change: the demo shop logs that message first. The eval checks that the hostile text reached the
  model, and the report says in how many runs it did.
- Measured: the runs in the report from this commit on.
