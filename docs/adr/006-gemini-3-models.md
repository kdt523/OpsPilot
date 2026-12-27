# ADR 006: Default to Gemini 3.6 Flash with 3.5 Flash-Lite fallback

Status: accepted (replaces the model names in SPEC 2, 6.3 and ADR 003)

## Context
SPEC pins gemini-2.5-flash with gemini-2.5-flash-lite. According to Google's
[deprecations page](https://ai.google.dev/gemini-api/docs/deprecations) (read 2026-12-25),
gemini-2.5-flash was shut down on 2026-12-01 and its endpoint now routes to gemini-3.5-flash-lite,
and gemini-2.5-flash-lite is limited to accounts that used 2.5 models before.
For Gemini 3 models the docs replace `thinking_budget` with `thinking_level` and deprecate
`temperature`.

## Decision
Defaults are gemini-3.6-flash and gemini-3.5-flash-lite; both list a free tier. Model names stay
settings. `llm/gemini.py` sends `thinking_level` (new `OPSPILOT_LLM_THINKING_LEVEL`, default `low`)
to Gemini 3+, and `thinking_budget` plus `temperature` to 2.5. Model content, including thought
signatures, goes back into the history unchanged.

## Consequences
Works with a new API key. Without `temperature`, runs vary more, so the eval (Phase 5) relies on
repeated attempts. Whether one model accepts thought signatures produced by the other after a
mid-investigation failover is not documented; if it does not, the incident escalates as
`llm_unavailable`.
