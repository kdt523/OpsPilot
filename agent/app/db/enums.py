"""Enums shared by the database, the agent and the API (DATA_MODEL section 2).

Every value here is also enforced by a Postgres CHECK constraint (see db/models.py).
"""

from __future__ import annotations

from enum import StrEnum


class IncidentSource(StrEnum):
    """Where an incident came from."""

    ALERTMANAGER = "alertmanager"
    MANUAL = "manual"
    EVAL = "eval"


class IncidentStatus(StrEnum):
    """Incident lifecycle states; legal moves live in db/transitions.py."""

    RECEIVED = "received"
    INVESTIGATING = "investigating"
    DIAGNOSED = "diagnosed"
    AWAITING_APPROVAL = "awaiting_approval"
    REMEDIATING = "remediating"
    VERIFYING = "verifying"
    RESOLVED = "resolved"
    ESCALATED = "escalated"


TERMINAL_STATUSES: frozenset[IncidentStatus] = frozenset(
    {IncidentStatus.RESOLVED, IncidentStatus.ESCALATED}
)


class Severity(StrEnum):
    """Alert severities OpsPilot stores."""

    CRITICAL = "critical"
    WARNING = "warning"
    INFO = "info"


class Category(StrEnum):
    """Root-cause categories the agent may choose from."""

    BAD_DEPLOY = "bad_deploy"
    IMAGE_PULL = "image_pull"
    CRASHLOOP_CONFIG = "crashloop_config"
    OOM = "oom"
    DNS_OR_NETWORK = "dns_or_network"
    DEPENDENCY_DOWN = "dependency_down"
    PROBE_MISCONFIG = "probe_misconfig"
    RESOURCE_THROTTLING = "resource_throttling"
    UNKNOWN = "unknown"


class StepKind(StrEnum):
    """Kinds of trace rows in agent_steps."""

    LLM_CALL = "llm_call"
    TOOL_CALL = "tool_call"
    POLICY = "policy"
    ACTION = "action"
    VERIFY = "verify"
    NOTE = "note"
    ERROR = "error"


class ActionTool(StrEnum):
    """Remediations the agent may propose."""

    ROLLOUT_RESTART = "rollout_restart"
    ROLLOUT_UNDO = "rollout_undo"
    SCALE = "scale"


class Risk(StrEnum):
    """Policy engine verdicts."""

    AUTO = "auto"
    APPROVAL = "approval"
    DENIED = "denied"


class ActionStatus(StrEnum):
    """Action lifecycle states."""

    PROPOSED = "proposed"
    BLOCKED = "blocked"
    AWAITING_APPROVAL = "awaiting_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"
    EXECUTED = "executed"
    FAILED = "failed"


class EscalationReason(StrEnum):
    """Why an incident was handed to a human; stored as `<reason>` or `<reason>:<detail>`."""

    LOW_CONFIDENCE = "low_confidence"
    UNKNOWN_CATEGORY = "unknown_category"
    NO_ACTIONS_PROPOSED = "no_actions_proposed"
    NO_DIAGNOSIS = "no_diagnosis"
    INVALID_DIAGNOSIS = "invalid_diagnosis"
    BUDGET_EXHAUSTED = "budget_exhausted"
    LLM_DAILY_CAP = "llm_daily_cap"
    LLM_UNAVAILABLE = "llm_unavailable"
    REJECTED_BY_HUMAN = "rejected_by_human"
    APPROVAL_TIMEOUT = "approval_timeout"
    ACTION_FAILED = "action_failed"
    VERIFY_TIMEOUT = "verify_timeout"
    TARGET_NOT_FOUND = "target_not_found"
    INTERNAL_ERROR = "internal_error"
