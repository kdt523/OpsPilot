"""Deterministic policy engine (F13). The model proposes; this decides. No I/O, no LLM."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from importlib import resources
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

from app.db.enums import Risk


class _Strict(BaseModel):
    """A typo in the policy file must fail at startup, not silently loosen a rule."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class Constraints(_Strict):
    """Bounds for `scale`."""

    replicas_min: int = Field(ge=1)
    replicas_max: int = Field(ge=1)


class Rule(_Strict):
    """One rule; the first whose tool and namespace match applies."""

    tool: str
    namespaces: list[str]
    risk: Risk
    reason: str
    constraints: Constraints | None = None


class Defaults(_Strict):
    """Applied when no rule matches."""

    risk: Risk
    reason: str


class PolicyConfig(_Strict):
    """The whole policy.yaml."""

    defaults: Defaults
    deny_namespaces: list[str]
    approval_timeout_minutes: int = Field(ge=1)
    cooldown_minutes: int = Field(default=5, ge=0)
    rules: list[Rule]


@dataclass(frozen=True)
class ActionRequest:
    """What the engine judges. Plain strings, because the values come from model output."""

    tool: str
    namespace: str
    deployment: str
    args: dict[str, Any]


@dataclass(frozen=True)
class Facts:
    """Cluster state gathered by flow.py right before the decision."""

    deployment_exists: bool
    current_replicas: int | None = None
    current_revision: int | None = None
    # For rollbacks: revisions that still exist, and those a rollback has already repaired.
    older_revisions: frozenset[int] = frozenset()
    bad_revisions: frozenset[int] = frozenset()


@dataclass(frozen=True)
class Decision:
    """The verdict and why."""

    risk: Risk
    reason: str


def rollback_target(wanted: int | None, facts: Facts) -> int | None:
    """The revision a rollback would go to. Decided before the approval, so that a human approves
    a revision and not "whatever is previous by then".

    A wanted revision counts if it still exists and was not rolled back from. Otherwise it is the
    newest such revision: after a repair the *previous* revision is the broken one.
    """
    current = facts.current_revision
    if wanted is not None and (
        wanted in facts.older_revisions - facts.bad_revisions
        or current is None
        or not 0 < wanted < current
    ):
        return wanted  # usable, or invalid and will be denied
    return max(facts.older_revisions - facts.bad_revisions, default=None)


def load_policy(text: str | None = None) -> PolicyConfig:
    """Parse and validate policy.yaml. Raises on any mistake, which stops the worker."""
    if text is None:
        text = resources.files("app.actions").joinpath("policy.yaml").read_text(encoding="utf-8")
    return PolicyConfig.model_validate(yaml.safe_load(text))


class PolicyEngine:
    """Evaluates actions against one policy and the target namespaces."""

    def __init__(self, config: PolicyConfig, target_namespaces: Collection[str]) -> None:
        self.config = config
        self._targets = frozenset(target_namespaces)

    def evaluate(self, action: ActionRequest, facts: Facts) -> Decision:
        """auto, approval or denied."""

        def denied(reason: str) -> Decision:
            return Decision(Risk.DENIED, reason)

        if action.namespace in self.config.deny_namespaces:
            return denied("namespace denied")
        if action.namespace not in self._targets:
            return denied("namespace not targeted")
        if not facts.deployment_exists:
            return denied("deployment not found")
        for rule in self.config.rules:
            if rule.tool == action.tool and action.namespace in rule.namespaces:
                break
        else:
            return Decision(self.config.defaults.risk, self.config.defaults.reason)

        if action.tool == "scale":
            replicas = action.args.get("replicas")
            if type(replicas) is not int:  # bool is an int too
                return denied("replicas required")
            # Without explicit bounds nothing may be scaled, least of all to zero.
            limits = rule.constraints
            if limits is None or not limits.replicas_min <= replicas <= limits.replicas_max:
                return denied("replicas out of bounds")
        if action.tool == "rollout_undo":
            revision = action.args.get("to_revision")
            if revision is None:
                return denied("no older revision that is known to work")
            if type(revision) is not int or revision < 1:
                return denied("invalid revision")
            if facts.current_revision is None or revision >= facts.current_revision:
                return denied("revision is not older than the current one")
            if revision in facts.bad_revisions:
                return denied(f"revision {revision} was rolled back before because it was broken")
        return Decision(rule.risk, rule.reason)
