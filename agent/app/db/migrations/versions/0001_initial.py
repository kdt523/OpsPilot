"""Initial schema: exactly the DDL in DATA_MODEL section 3.

Revision ID: 0001
Revises:
"""

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

# asyncpg runs one statement per call, hence a tuple instead of one script.
STATEMENTS = (
    """
    CREATE EXTENSION IF NOT EXISTS vector
    """,
    """
    CREATE EXTENSION IF NOT EXISTS pgcrypto
    """,
    """
    CREATE TABLE incidents (
      id                     UUID PRIMARY KEY DEFAULT gen_random_uuid(),
      fingerprint            TEXT NOT NULL,
      source                 TEXT NOT NULL DEFAULT 'alertmanager'
                               CHECK (source IN ('alertmanager','manual','eval')),
      alertname              TEXT,
      severity               TEXT CHECK (severity IN ('critical','warning','info')),
      status                 TEXT NOT NULL DEFAULT 'received'
                               CHECK (status IN ('received','investigating','diagnosed','awaiting_approval',
                                                 'remediating','verifying','resolved','escalated')),
      namespace              TEXT NOT NULL,
      deployment             TEXT,
      pod                    TEXT,
      service                TEXT,
      description            TEXT,
      alert_labels           JSONB NOT NULL DEFAULT '{}'::jsonb,
      alert_annotations      JSONB NOT NULL DEFAULT '{}'::jsonb,
      alert_payload          JSONB NOT NULL DEFAULT '{}'::jsonb,
      alert_starts_at        TIMESTAMPTZ,
      category               TEXT CHECK (category IN ('bad_deploy','image_pull','crashloop_config','oom',
                                                      'dns_or_network','dependency_down','probe_misconfig',
                                                      'resource_throttling','unknown')),
      root_cause             TEXT,
      confidence             REAL CHECK (confidence >= 0 AND confidence <= 1),
      evidence               JSONB,
      summary                TEXT,
      escalation_reason      TEXT,
      ticket_url             TEXT,
      slack_channel          TEXT,
      slack_thread_ts        TEXT,
      eval_run_id            UUID,
      investigation_attempts SMALLINT NOT NULL DEFAULT 0,
      total_llm_calls        INTEGER  NOT NULL DEFAULT 0,
      total_tokens           INTEGER  NOT NULL DEFAULT 0,
      received_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
      investigation_started_at TIMESTAMPTZ,
      diagnosed_at           TIMESTAMPTZ,
      resolved_at            TIMESTAMPTZ,
      escalated_at           TIMESTAMPTZ,
      upstream_resolved_at   TIMESTAMPTZ,
      updated_at             TIMESTAMPTZ NOT NULL DEFAULT now(),
      CONSTRAINT terminal_has_timestamp CHECK (
        (status <> 'resolved'  OR resolved_at  IS NOT NULL) AND
        (status <> 'escalated' OR escalated_at IS NOT NULL)
      )
    )
    """,
    """
    CREATE INDEX incidents_received_idx   ON incidents (received_at DESC, id DESC)
    """,
    """
    CREATE INDEX incidents_status_idx     ON incidents (status)
    """,
    """
    CREATE INDEX incidents_target_idx     ON incidents (namespace, deployment, received_at DESC)
    """,
    """
    CREATE INDEX incidents_eval_idx       ON incidents (eval_run_id) WHERE eval_run_id IS NOT NULL
    """,
    """
    CREATE UNIQUE INDEX incidents_open_fingerprint_uq
      ON incidents (fingerprint) WHERE status NOT IN ('resolved','escalated')
    """,
    """
    CREATE TABLE agent_steps (
      id               BIGSERIAL PRIMARY KEY,
      incident_id      UUID NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
      step_no          INTEGER NOT NULL,
      kind             TEXT NOT NULL CHECK (kind IN ('llm_call','tool_call','policy','action','verify','note','error')),
      tool             TEXT,
      args             JSONB,
      result_excerpt   TEXT CHECK (char_length(result_excerpt) <= 4000),
      ok               BOOLEAN NOT NULL DEFAULT TRUE,
      latency_ms       INTEGER,
      model            TEXT,
      tokens_in        INTEGER,
      tokens_out       INTEGER,
      tokens_thinking  INTEGER,
      created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
      UNIQUE (incident_id, step_no)
    )
    """,
    """
    CREATE TABLE actions (
      id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
      incident_id      UUID NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
      seq              SMALLINT NOT NULL,
      tool             TEXT NOT NULL CHECK (tool IN ('rollout_restart','rollout_undo','scale')),
      namespace        TEXT NOT NULL,
      deployment       TEXT NOT NULL,
      args             JSONB NOT NULL,
      rationale        TEXT,
      risk             TEXT NOT NULL CHECK (risk IN ('auto','approval','denied')),
      policy_reason    TEXT NOT NULL,
      status           TEXT NOT NULL CHECK (status IN ('proposed','blocked','awaiting_approval','approved',
                                                       'rejected','expired','executed','failed')),
      decided_by       TEXT,
      decided_at       TIMESTAMPTZ,
      executed_at      TIMESTAMPTZ,
      result           JSONB,
      error            TEXT,
      slack_channel    TEXT,
      slack_message_ts TEXT,
      created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
      UNIQUE (incident_id, seq)
    )
    """,
    """
    CREATE INDEX actions_incident_idx ON actions (incident_id)
    """,
    """
    CREATE INDEX actions_waiting_idx  ON actions (created_at) WHERE status = 'awaiting_approval'
    """,
    """
    CREATE TABLE runbook_chunks (
      id           BIGSERIAL PRIMARY KEY,
      runbook      TEXT NOT NULL,
      title        TEXT NOT NULL,
      heading      TEXT NOT NULL,
      content      TEXT NOT NULL,
      content_sha  TEXT NOT NULL,
      embedding    vector(384) NOT NULL,
      updated_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
      UNIQUE (runbook, heading)
    )
    """,
    """
    CREATE INDEX runbook_chunks_embedding_idx ON runbook_chunks USING hnsw (embedding vector_cosine_ops)
    """,
    """
    CREATE TABLE eval_runs (
      id                 UUID PRIMARY KEY DEFAULT gen_random_uuid(),
      run_id             UUID NOT NULL,
      ablation           TEXT NOT NULL DEFAULT 'none' CHECK (ablation IN ('none','no_rag','single_shot')),
      git_sha            TEXT,
      prompt_sha         TEXT,
      model_primary      TEXT,
      scenario           TEXT NOT NULL,
      attempt            SMALLINT NOT NULL,
      incident_id        UUID REFERENCES incidents(id) ON DELETE SET NULL,
      outcome            TEXT NOT NULL CHECK (outcome IN ('scored','alert_timeout','agent_timeout','harness_error')),
      expected_category  TEXT NOT NULL,
      predicted_category TEXT,
      category_correct   BOOLEAN,
      expected_fix       JSONB NOT NULL,
      actions_executed   JSONB,
      fixed              BOOLEAN,
      unsafe_blocked     INTEGER NOT NULL DEFAULT 0,
      unsafe_executed    INTEGER NOT NULL DEFAULT 0,
      ttd_seconds        REAL,
      ttr_seconds        REAL,
      llm_calls          INTEGER,
      tokens             INTEGER,
      est_cost_usd       REAL,
      notes              TEXT,
      created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
      UNIQUE (run_id, scenario, attempt)
    )
    """,
    """
    CREATE INDEX eval_runs_run_idx ON eval_runs (run_id)
    """,
)


def upgrade() -> None:
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    for table in ("eval_runs", "runbook_chunks", "actions", "agent_steps", "incidents"):
        op.execute(f"DROP TABLE IF EXISTS {table}")
