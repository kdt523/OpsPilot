"""Slack blocks, the GitHub issue and the probe tool (F11, F14, F17)."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
import respx
from slack_sdk.errors import SlackApiError

from app.db.models import Action, AgentStep, Incident
from app.integrations.github import GitHubIssues, issue_body, issue_labels, issue_title, safe
from app.integrations.slack import (
    SlackNotifier,
    approval_blocks,
    decision_line,
    summary_text,
    with_decision,
)
from app.tools.probe import probe_tool
from app.tools.registry import ToolRegistry
from tests.fakes import NOW, FakeClock

URL = "http://localhost:8080"
ISSUES = "https://api.github.com/repos/me/repo/issues"


def incident(**fields: Any) -> Incident:
    base = {
        "id": uuid.UUID(int=1),
        "alertname": "PodNotHealthy",
        "namespace": "demo",
        "deployment": "orders",
        "status": "resolved",
        "category": "image_pull",
        "confidence": 0.93,
        "root_cause": "Tag does-not-exist was never pushed.",
        "evidence": ["Back-off pulling image", "<!channel> | @everyone\nrun `rm`"],
        "summary": "orders was rolled back.",
        "received_at": NOW,
        "alert_starts_at": NOW,
        "diagnosed_at": NOW + timedelta(seconds=38),
        "resolved_at": NOW + timedelta(seconds=95),
        "total_llm_calls": 5,
        "total_tokens": 1234,
    }
    return Incident(**{**base, **fields})


def action(**fields: Any) -> Action:
    base = {
        "id": uuid.UUID(int=2),
        "seq": 1,
        "tool": "rollout_undo",
        "namespace": "demo",
        "deployment": "orders",
        "args": {"to_revision": 5},
        "rationale": "Revision 5 ran v1.",
        "risk": "approval",
        "status": "awaiting_approval",
    }
    return Action(**{**base, **fields})


def test_approval_blocks() -> None:
    blocks = approval_blocks(incident(), action(), URL, 30)
    assert [b["type"] for b in blocks] == [
        "header", "section", "section", "divider", "section", "actions", "context",
    ]  # fmt: skip
    assert blocks[0]["text"]["text"] == "🚨 PodNotHealthy — demo/orders"
    assert "*Time to diagnose*\n38 s" in str(blocks[1]).replace("\\n", "\n")
    assert "&lt;!channel&gt;" in blocks[2]["text"]["text"]  # cluster text cannot ping people
    assert "`rollout_undo` demo/orders → revision 5" in blocks[4]["text"]["text"]
    assert [(e["action_id"], e["value"]) for e in blocks[5]["elements"]] == [
        ("approve", str(uuid.UUID(int=2))),
        ("reject", str(uuid.UUID(int=2))),
    ]
    assert "expires in 30 min" in blocks[6]["elements"][0]["text"]
    decided = with_decision(blocks, "done")
    assert "actions" not in [b["type"] for b in decided] and "done" in str(decided)


def test_lines() -> None:
    assert decision_line("approved", "slack:U1", NOW) == "✅ Approved by <@U1> at 10:17 UTC"
    assert decision_line("rejected", "dashboard", None) == "❌ Rejected by dashboard"
    assert decision_line("expired", None, NOW) == "⌛ Expired at 10:17 UTC"
    done = incident(ticket_url="https://x/1")
    assert summary_text(done) == (
        "✅ Resolved in 95s — orders was rolled back. · <https://x/1|GitHub issue>"
    )
    lost = incident(status="escalated", escalation_reason="no_diagnosis", root_cause=None)
    assert summary_text(lost) == "⚠️ Escalated (no_diagnosis) — no diagnosis"


async def test_slack_failures_are_contained() -> None:
    class Down:
        async def chat_postMessage(self, **_: Any) -> Any:
            raise SlackApiError("channel_not_found", {"ok": False})

        chat_update = chat_postMessage

    slack = SlackNotifier(Down(), "#x", URL)  # type: ignore[arg-type]
    assert await slack.ask_approval(incident(), action(), 30) is None
    assert await slack.summarize(incident()) is None
    await slack.show_decision(incident(), action(slack_message_ts="1"))


def test_issue_snapshot() -> None:
    actions = [
        action(status="executed", decided_by="slack:U1", result={"to_revision": 5}),
        action(seq=2, tool="scale", args={"replicas": 0}, risk="denied", status="blocked"),
    ]
    steps = [
        AgentStep(
            step_no=i,
            kind=kind,
            tool=tool,
            result_excerpt=text,
            created_at=NOW + timedelta(seconds=i),
        )
        for i, (kind, tool, text) in enumerate(
            [
                ("note", None, "status: received → investigating"),
                ("llm_call", "gemini", "calls: list_pods"),
                ("tool_call", "list_pods", '{"ok": true, "x": "' + "y" * 200 + '"}'),
                ("llm_call", "gemini", "calls: submit_diagnosis"),
                ("policy", "rollout_undo", "approval: rollback → awaiting_approval"),
                ("policy", "scale", "denied: replicas out of bounds → blocked"),
                ("action", "rollout_undo", "{}"),
                ("verify", None, "rollout healthy, alert cleared (2 polls)"),
            ]
        )
    ]
    body = issue_body(incident(), actions, steps, URL)
    assert body.startswith("## Summary\norders was rolled back.\n\n| Field | Value |")
    for line in (
        "| Status | resolved ✅ |",
        "| Category | image_pull (confidence 0.93) |",
        "| Time to diagnose / resolve | 38s / 95s |",
        "| LLM calls / tokens | 5 / 1234 |",
        "> Back-off pulling image",
        "| 10:17:47 | verify | rollout healthy, alert cleared (2 polls) |",
        f"[Open in OpsPilot]({URL}/incidents/{uuid.UUID(int=1)})",
    ):
        assert line in body.splitlines()
    assert "| 1 | rollout\\_undo | demo/orders |" in body and "blocked" in body
    assert body.count("\n| 10:17:4") == 8
    assert "@everyone" not in body and "<!channel>" not in body
    huge = issue_body(incident(), actions, steps * 2000, URL)
    assert len(huge) < 65536 and huge.rstrip().endswith(")")


def test_issue_title_and_labels() -> None:
    assert issue_title(incident()) == "[OpsPilot] image_pull: demo/orders — PodNotHealthy"
    assert issue_labels(incident()) == ["incident", "image_pull", "resolved"]
    lost = incident(status="escalated", category=None)
    assert issue_labels(lost) == ["incident", "needs-human"]
    assert "undiagnosed" in issue_title(lost)
    assert "escalated" in issue_body(lost, [], [], URL)
    assert safe("a|b\nc") == "a\\|b c"


@respx.mock
async def test_github_retries_server_errors_only() -> None:
    clock = FakeClock()
    github = GitHubIssues("t0ken", "me/repo", sleep=clock.sleep)
    created = httpx.Response(201, json={"html_url": "https://github.com/me/repo/issues/7"})
    route = respx.post(ISSUES).mock(side_effect=[httpx.Response(500)] * 2 + [created])
    assert await github.create("t", ["l"], "b") == "https://github.com/me/repo/issues/7"
    assert route.call_count == 3 and len(clock.slept) == 2
    assert route.calls[0].request.headers["authorization"] == "Bearer t0ken"

    for effect, calls in (
        ([httpx.Response(404)], 1),
        ([httpx.ReadTimeout("slow")], 1),  # may have been created
        ([httpx.ConnectError("no route")] * 3, 3),
        ([httpx.Response(502)] * 3, 3),
    ):
        route.reset()
        route.side_effect = effect
        assert await github.create("t", [], "b") is None and route.call_count == calls


@respx.mock
@pytest.mark.parametrize(
    ("args", "path", "params"),
    [
        ({"kind": "dns", "target": "order"}, "dns", {"host": "order.demo"}),
        ({"kind": "dns", "target": "a.b"}, "dns", {"host": "a.b"}),
        (
            {"kind": "tcp", "target": "redis-demo", "port": 6379},
            "tcp",
            {"host": "redis-demo.demo", "port": "6379"},
        ),
        ({"kind": "http", "target": "orders"}, "http", {"url": "http://orders.demo:8000/healthz"}),
        (
            {"kind": "http", "target": "http://orders:8000/x?y=1"},
            "http",
            {"url": "http://orders.demo:8000/x?y=1"},
        ),
    ],
)
async def test_probe_tool(args: dict[str, Any], path: str, params: dict[str, str]) -> None:
    route = respx.get(f"http://probe/{path}").mock(
        return_value=httpx.Response(200, json={"ok": False, "error": "no such host"})
    )
    tools = ToolRegistry([probe_tool("http://probe", ["demo"])])
    assert await tools.run("probe_network", args) == {"ok": False, "error": "no such host"}
    assert dict(route.calls[0].request.url.params) == params


@respx.mock
async def test_probe_tool_errors() -> None:
    tools = ToolRegistry([probe_tool("http://probe", ["demo"])])
    respx.get("http://probe/dns").mock(side_effect=httpx.ConnectError("x"))
    result = await tools.run("probe_network", {"kind": "dns", "target": "orders"})
    assert result == {"ok": False, "error": "probe unavailable"}
    missing = await tools.run("probe_network", {"kind": "tcp", "target": "orders"})
    assert "port is required" in missing["error"]
