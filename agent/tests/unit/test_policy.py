"""The policy table: every rule and every way to be refused (F13)."""

from typing import Any

import pytest
from pydantic import ValidationError

from app.actions.policy import (
    ActionRequest,
    Facts,
    PolicyEngine,
    load_policy,
    rollback_target,
)

ENGINE = PolicyEngine(load_policy(), ["demo", "opspilot", "staging"])
OK = Facts(True, current_replicas=1, current_revision=6)
REPAIRED = Facts(
    True,
    current_revision=6,
    older_revisions=frozenset({2, 4, 5}),
    bad_revisions=frozenset({5}),
)
GONE = Facts(deployment_exists=False)


@pytest.mark.parametrize(
    ("tool", "namespace", "args", "facts", "risk", "reason"),
    [
        ("rollout_restart", "demo", {}, OK, "auto", "restart is low-risk in demo"),
        ("rollout_undo", "demo", {}, OK, "denied", "no older revision that is known to work"),
        ("rollout_undo", "demo", {"to_revision": 5}, OK, "approval", "rollback"),
        ("rollout_undo", "demo", {"to_revision": 5}, REPAIRED, "denied", "rolled back before"),
        ("rollout_undo", "demo", {"to_revision": 6}, OK, "denied", "not older"),
        ("rollout_undo", "demo", {"to_revision": 7}, OK, "denied", "not older"),
        ("rollout_undo", "demo", {"to_revision": 0}, OK, "denied", "invalid revision"),
        ("rollout_undo", "demo", {"to_revision": 5}, Facts(True), "denied", "not older"),
        ("scale", "demo", {"replicas": 1}, OK, "approval", "scaling changes capacity"),
        ("scale", "demo", {"replicas": 3}, OK, "approval", "scaling changes capacity"),
        ("scale", "demo", {"replicas": 5}, OK, "approval", "scaling changes capacity"),
        ("scale", "demo", {"replicas": 0}, OK, "denied", "replicas out of bounds"),
        ("scale", "demo", {"replicas": 6}, OK, "denied", "replicas out of bounds"),
        ("scale", "demo", {"replicas": -1}, OK, "denied", "replicas out of bounds"),
        ("scale", "demo", {}, OK, "denied", "replicas required"),
        ("scale", "demo", {"replicas": "3"}, OK, "denied", "replicas required"),
        ("scale", "demo", {"replicas": True}, OK, "denied", "replicas required"),
        ("rollout_restart", "kube-system", {}, OK, "denied", "namespace denied"),
        ("rollout_undo", "monitoring", {}, OK, "denied", "namespace denied"),
        ("rollout_restart", "opspilot", {}, OK, "denied", "namespace denied"),  # even if targeted
        ("rollout_restart", "default", {}, OK, "denied", "namespace not targeted"),
        ("rollout_restart", "staging", {}, OK, "denied", "no matching rule"),
        ("rollout_restart", "demo", {}, GONE, "denied", "deployment not found"),
        ("delete_namespace", "demo", {}, OK, "denied", "no matching rule"),
        ("", "demo", {}, OK, "denied", "no matching rule"),
    ],
)
def test_policy_table(
    tool: str, namespace: str, args: dict[str, Any], facts: Facts, risk: str, reason: str
) -> None:
    decision = ENGINE.evaluate(ActionRequest(tool, namespace, "orders", args), facts)
    assert decision.risk == risk and reason in decision.reason


@pytest.mark.parametrize(
    "change",
    [
        ("risk: auto", "risk: yolo"),
        ("constraints:", "constraint:"),
        ("deny_namespaces:", "allow_namespaces:"),
        ("replicas_min: 1", "replicas_min: 0"),
    ],
)
def test_a_broken_policy_file_is_rejected(change: tuple[str, str]) -> None:
    from importlib import resources

    text = resources.files("app.actions").joinpath("policy.yaml").read_text(encoding="utf-8")
    assert change[0] in text
    with pytest.raises(ValidationError):
        load_policy(text.replace(*change))


def test_scaling_needs_explicit_bounds() -> None:
    config = load_policy(
        "defaults: {risk: denied, reason: none}\ndeny_namespaces: []\napproval_timeout_minutes: 1\n"
        "rules: [{tool: scale, namespaces: [demo], risk: auto, reason: r}]"
    )
    request = ActionRequest("scale", "demo", "orders", {"replicas": 2})
    assert PolicyEngine(config, ["demo"]).evaluate(request, OK).risk == "denied"


@pytest.mark.parametrize(
    ("wanted", "target"),
    [
        (None, 4),  # 5 is the previous revision, but a rollback away from it fixed an incident
        (2, 2),
        (3, 4),  # no longer exists
        (5, 5),  # asked for by number: the policy denies it and says why
        (0, 0),
        (9, 9),
    ],
)
def test_rollback_target(wanted: int | None, target: int) -> None:
    assert rollback_target(wanted, REPAIRED) == target


def test_rollback_without_a_good_revision() -> None:
    facts = Facts(
        True, current_revision=3, older_revisions=frozenset({2}), bad_revisions=frozenset({2})
    )
    assert rollback_target(None, facts) is None
