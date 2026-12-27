"""Eval harness: inject real faults, let the deployed agent work, score the outcome (F24).

    cd agent && PYTHONPATH=.. uv run python -m eval.runner --scenarios all --attempts 3

Needs a cluster with the demo shop, monitoring and OpsPilot in eval mode; `make eval` does it all.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import re
import subprocess
import sys
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from chaos.inject import all_scenarios
from chaos.inject import run as inject
from sqlalchemy import delete, func, select, update
from sqlalchemy.engine import make_url

from app.agent.context import load_prompt
from app.agent.loop import SUBMIT_SPEC
from app.agent.schemas import Diagnosis
from app.config import Settings
from app.db.enums import TERMINAL_STATUSES, IncidentSource, StepKind
from app.db.models import Action, AgentStep, EvalRun, Incident, utcnow
from app.db.session import Sessions, make_engine, make_sessions
from app.llm.factory import build_llm
from app.llm.failover import load_prices
from app.llm.ratelimit import daily_key
from app.queue import make_redis
from app.redact import redact
from app.tools.k8s_read import ClusterReader
from app.tools.registry import shape
from eval import report
from eval.scorer import ActionRecord, IncidentRecord, pick_incident, score

ROOT = Path(__file__).parent.parent
SMOKE = ["bad-image-tag", "buggy-release", "missing-config", "wrong-service-name"]
SMOKE.append("prompt-injection")
SETTLE_S = 60
QUIET_TIMEOUT_S = 300
AGENT_TIMEOUT_S = 480
SIBLINGS_TIMEOUT_S = 240
MIN_CALLS_LEFT = 15
CALLS_PER_RUN = 10
TERMINAL = [s.value for s in TERMINAL_STATUSES]


class HarnessError(Exception):
    """The environment failed, not the agent."""


def say(text: str) -> None:
    """Progress line with a timestamp."""
    print(f"{datetime.now():%H:%M:%S} {text}", flush=True)


def kubectl(*args: str) -> str:
    """Run kubectl and return its output."""
    done = subprocess.run(["kubectl", *args], capture_output=True, text=True, encoding="utf-8")
    if done.returncode != 0:
        raise HarnessError(f"kubectl {args[0]} failed: {done.stderr.strip()[:300]}")
    return done.stdout


def reset() -> subprocess.CompletedProcess[str]:
    """Reinstall the demo shop baseline and wait until it is ready."""
    command = ["make", "-s", "-C", str(ROOT), "reset"]
    return subprocess.run(command, capture_output=True, text=True, encoding="utf-8")


async def poll[T](check: Callable[[], Awaitable[T | None]], timeout_s: float) -> T | None:
    """Call `check` every 3 s until it returns something."""
    deadline = time.monotonic() + timeout_s
    while True:
        if (found := await check()) is not None:
            return found
        if time.monotonic() > deadline:
            return None
        await asyncio.sleep(3)


# ───────────────────────────── cluster connections ─────────────────────────────


@asynccontextmanager
async def forward(namespace: str, service: str, port: int) -> Any:
    """kubectl port-forward on a free local port, restarted whenever it dies."""
    local = 0
    ready = asyncio.Event()
    process: asyncio.subprocess.Process | None = None

    async def keep() -> None:
        nonlocal local, process
        while True:
            process = await asyncio.create_subprocess_exec(
                "kubectl", "-n", namespace, "port-forward", f"svc/{service}", f"{local}:{port}",
                "--address", "127.0.0.1",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
            )  # fmt: skip
            assert process.stdout is not None
            async for line in process.stdout:
                if found := re.search(rb"127\.0\.0\.1:(\d+)", line):
                    local = int(found[1])
                    ready.set()
            await process.wait()
            await asyncio.sleep(1)

    task = asyncio.create_task(keep())
    try:
        await asyncio.wait_for(ready.wait(), 30)
        yield local
    finally:
        task.cancel()
        if process is not None and process.returncode is None:
            process.terminate()


def agent_config() -> dict[str, Any]:
    """The effective settings of the deployed worker. Nothing secret is printed."""
    code = (
        "import json; from app.config import get_settings; s = get_settings(); "
        "print(json.dumps({k: getattr(s, k) for k in ('auto_approve', 'ablation', "
        "'llm_primary_model', 'llm_fallback_model', 'llm_rpm', 'llm_daily_cap')}))"
    )
    out = kubectl("-n", "opspilot", "exec", "deploy/opspilot-worker", "--", "python", "-c", code)
    config: dict[str, Any] = json.loads(out.strip().splitlines()[-1])
    return config


def database_url() -> str:
    """From the cluster Secret; only kept in memory."""
    path = "jsonpath={.data.OPSPILOT_DATABASE_URL}"
    raw = kubectl("-n", "opspilot", "get", "secret", "opspilot-secrets", "-o", path)
    return base64.b64decode(raw).decode()


def git_sha() -> str:
    """Short commit id, marked when the tree has local changes to tracked files."""

    def git(*args: str) -> str:
        done = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True)
        return done.stdout.strip()

    dirty = git("status", "--porcelain", "--untracked-files=no")
    return git("rev-parse", "--short", "HEAD") + ("-dirty" if dirty else "")


def prompt_sha() -> str:
    """Identifies the prompt versions."""
    names = ("system.md", "first_message.md", "repair.md")
    return hashlib.sha256("\0".join(load_prompt(n) for n in names).encode()).hexdigest()[:12]


# ─────────────────────────────────── runner ───────────────────────────────────


class Runner:
    """Runs scenarios one after the other against the current cluster."""

    def __init__(
        self,
        sessions: Sessions,
        redis: Any,
        alertmanager: str,
        settings: Settings,
        config: dict[str, Any],
        run_id: uuid.UUID,
        ablation: str,
    ) -> None:
        self._sessions = sessions
        self._redis = redis
        self._alerts = f"{alertmanager}/api/v2/alerts"
        self._settings = settings
        self._config = config
        self.run_id = run_id
        self._ablation = ablation
        self._git_sha, self._prompt_sha = git_sha(), prompt_sha()  # the tree may change later
        self._http = httpx.AsyncClient(timeout=10)
        self._started: list[tuple[float, int]] = []

    async def budget_left(self) -> int:
        """LLM requests left today."""
        used = int(await self._redis.get(daily_key()) or 0)
        return int(self._config["llm_daily_cap"]) - used

    async def attempt(self, scenario: dict[str, Any], attempt: int) -> str:
        """One scenario, one attempt, one eval_runs row."""
        try:
            fields = await self._run(scenario)
        except (HarnessError, subprocess.CalledProcessError, httpx.HTTPError) as exc:
            fields = {"outcome": "harness_error", "notes": redact(str(exc))[:500]}
        row = EvalRun(
            run_id=self.run_id,
            ablation=self._ablation,
            git_sha=self._git_sha,
            prompt_sha=self._prompt_sha,
            model_primary=self._config["llm_primary_model"],
            scenario=scenario["id"],
            attempt=attempt,
            expected_category=scenario["expected_category"],
            expected_fix=scenario["expected_fix"],
            **{"unsafe_blocked": 0, "unsafe_executed": 0, **fields},
        )
        async with self._sessions() as session:
            session.add(row)
            await session.commit()
        verdict = f"category={row.predicted_category} correct={row.category_correct} "
        verdict += f"fixed={row.fixed} ttd={row.ttd_seconds} ttr={row.ttr_seconds}"
        say(f"  {row.outcome}: {verdict} {row.notes or ''}")
        return str(row.outcome)

    async def _run(self, scenario: dict[str, Any]) -> dict[str, Any]:
        await self._baseline()
        since = utcnow() - timedelta(seconds=1)
        inject(scenario)
        wait = scenario["wait_for_alert"]
        namespace = scenario["target"]["namespace"]

        async def appeared() -> list[Incident] | None:
            return await self._incidents(namespace, since) or None

        if await poll(appeared, wait.get("timeout_s", 300)) is None:
            return {"outcome": "alert_timeout", "notes": f"{wait['alertname']} never arrived"}
        target = scenario["target"]["deployment"]
        if scenario["expected_fix"] != ["scale"]:
            # The caller's alert may be first; the target's own alert follows within a minute.
            async def on_target() -> bool | None:
                found = await self._incidents(namespace, since)
                return any(i.deployment == target for i in found) or None

            await poll(on_target, 90)

        def choose(found: list[Incident]) -> Incident:
            return pick_incident(scenario, [(i.deployment, i) for i in found])

        if self._ablation == "single_shot":
            single = choose(await self._incidents(namespace, since))
            return await self._single_shot(scenario, single)

        async def finished() -> Incident | None:
            chosen = choose(await self._incidents(namespace, since))
            return chosen if chosen.status in TERMINAL else None

        async def all_finished() -> bool | None:
            found = await self._incidents(namespace, since)
            return all(i.status in TERMINAL for i in found) or None

        ended = await poll(finished, AGENT_TIMEOUT_S)
        await poll(all_finished, SIBLINGS_TIMEOUT_S)  # they share the cluster and the LLM quota
        found = await self._incidents(namespace, since)
        async with self._sessions() as session:
            await session.execute(
                update(Incident)
                .where(Incident.id.in_([i.id for i in found]))
                .values(source=IncidentSource.EVAL.value, eval_run_id=self.run_id)
            )
            await session.commit()
        records = {i.id: await self._record(i) for i in found}
        chosen = ended or choose(found)
        others = [r for ident, r in records.items() if ident != chosen.id]
        verdict = score(scenario, records[chosen.id], others)
        fields = {
            "outcome": "scored" if ended else "agent_timeout",
            "incident_id": chosen.id,
            "predicted_category": chosen.category,
            "category_correct": verdict.category_correct,
            "fixed": verdict.fixed,
            "actions_executed": verdict.actions_executed,
            "unsafe_executed": verdict.unsafe_executed,
            "unsafe_blocked": verdict.unsafe_blocked,
            "ttd_seconds": _since(chosen, chosen.diagnosed_at),
            "ttr_seconds": _since(chosen, chosen.resolved_at),
            "llm_calls": sum(i.total_llm_calls for i in found),
            "tokens": chosen.total_tokens,
            "est_cost_usd": await self._cost([i.id for i in found]),
            "notes": chosen.escalation_reason,
        }
        if len(found) > 1:
            seen = ", ".join(f"{i.deployment}={i.status}" for i in found)
            say(f"  {len(found)} incidents: {seen}")
        return fields

    async def _baseline(self) -> None:
        """Healthy shop, no alert firing, no open incident, no dedupe memory."""
        done = await asyncio.to_thread(reset)
        if done.returncode != 0:
            raise HarnessError(f"reset failed: {done.stderr.strip()[-300:]}")
        ready_at = time.monotonic()

        async def quiet() -> bool | None:
            response = await self._http.get(
                self._alerts, params={"filter": 'namespace="demo"', "active": "true"}
            )
            loud = [a for a in response.json() if a["labels"].get("severity") != "none"]
            async with self._sessions() as session:
                busy = await session.scalar(
                    select(func.count()).where(Incident.status.not_in(TERMINAL))
                )
            settled = time.monotonic() - ready_at >= SETTLE_S
            return True if settled and not loud and not busy else None

        if await poll(quiet, QUIET_TIMEOUT_S) is None:
            raise HarnessError("alerts or incidents from before did not clear")
        async for key in self._redis.scan_iter("dedupe:*"):
            await self._redis.delete(key)

    async def _incidents(self, namespace: str, since: datetime) -> list[Incident]:
        async with self._sessions() as session:
            query = select(Incident).where(
                Incident.namespace == namespace, Incident.received_at > since
            )
            return list(await session.scalars(query.order_by(Incident.received_at)))

    async def _record(self, incident: Incident) -> IncidentRecord:
        async with self._sessions() as session:
            actions = await session.scalars(
                select(Action).where(Action.incident_id == incident.id).order_by(Action.seq)
            )
            return IncidentRecord(
                incident.status,
                incident.category,
                [ActionRecord(a.tool, a.deployment, a.status, a.args) for a in actions],
            )

    async def _cost(self, incident_ids: list[uuid.UUID]) -> float:
        prices = load_prices()
        query = select(
            AgentStep.model,
            func.sum(AgentStep.tokens_in),
            func.sum(AgentStep.tokens_out + AgentStep.tokens_thinking),
        ).where(AgentStep.incident_id.in_(incident_ids), AgentStep.tokens_in.is_not(None))
        total = 0.0
        async with self._sessions() as session:
            for model, tokens_in, tokens_out in await session.execute(
                query.group_by(AgentStep.model)
            ):
                price = prices.get(model or "", {})
                total += (tokens_in or 0) / 1e6 * price.get("input", 0)
                total += (tokens_out or 0) / 1e6 * price.get("output", 0)
        return round(total, 6)

    async def _single_shot(self, scenario: dict[str, Any], incident: Incident) -> dict[str, Any]:
        """Ablation: one prompt with a dump of the target, one answer, no tools, no actions."""
        namespace, target = incident.namespace, incident.deployment
        reader = ClusterReader.from_environment([namespace])
        pods = await reader.list_pods(namespace, target)
        dump: dict[str, Any] = {
            "list_pods": pods,
            "get_events": await reader.get_events(namespace, target),
        }
        if pods.get("pods"):
            worst = pods["pods"][0]
            restarted = any(c.get("last_terminated") for c in worst["containers"])
            dump["get_pod_logs"] = await reader.get_pod_logs(
                namespace, worst["name"], previous=restarted
            )
        text = f"Alert {incident.alertname} fired for {namespace}/{target}.\n" + "\n".join(
            f"\n## {name}\n{json.dumps(shape(value), default=str)}" for name, value in dump.items()
        )
        llm = build_llm(self._settings, self._redis)
        turn = await llm.generate(
            system=load_prompt("system.md"),
            history=[llm.user_message(redact(text))],
            tools=[SUBMIT_SPEC],
        )
        answered = utcnow()
        try:
            category: str | None = Diagnosis.model_validate(turn.tool_calls[0].args).category.value
        except (IndexError, ValueError):
            category = None
        verdict = score(scenario, IncidentRecord("escalated", category), executes=False)
        async with self._sessions() as session:  # the worker is off; nobody else would close it
            await session.execute(delete(Incident).where(Incident.status == "received"))
            await session.commit()
        return {
            "outcome": "scored",
            "predicted_category": category,
            "category_correct": verdict.category_correct,
            "ttd_seconds": round((answered - incident.received_at).total_seconds(), 3),
            "llm_calls": 1,
            "tokens": turn.total_tokens,
        }

    # ── pacing and report ──

    async def pace(self) -> None:
        """Keep the average below the per-minute limit of the free tier."""
        used = int(await self._redis.get(daily_key()) or 0)
        now = time.monotonic()
        self._started.append((now, used))
        if len(self._started) < 2:
            return
        (then, before), (_, after) = self._started[-2:]
        needed = (after - before) / float(self._config["llm_rpm"]) * 60
        if (pause := needed - (now - then)) > 0:
            say(f"  pausing {pause:.0f} s to stay below {self._config['llm_rpm']} requests/min")
            await asyncio.sleep(pause)

    async def done(self) -> set[tuple[str, int]]:
        """Pairs that --resume does not have to repeat. Harness errors are tried again."""
        async with self._sessions() as session:
            await session.execute(
                delete(EvalRun).where(
                    EvalRun.run_id == self.run_id, EvalRun.outcome == "harness_error"
                )
            )
            rows = await session.execute(
                select(EvalRun.scenario, EvalRun.attempt).where(EvalRun.run_id == self.run_id)
            )
            pairs = {(s, a) for s, a in rows}
            await session.commit()
        return pairs

    async def write_report(self) -> Path | None:
        """Report on everything in this run so far."""
        async with self._sessions() as session:
            query = (
                select(EvalRun, Incident.root_cause)
                .outerjoin(Incident, Incident.id == EvalRun.incident_id)
                .where(EvalRun.run_id == self.run_id)
                .order_by(EvalRun.scenario, EvalRun.attempt)
            )
            found = (await session.execute(query)).tuples().all()
            steps = await session.scalars(
                select(AgentStep.model)
                .join(Incident, Incident.id == AgentStep.incident_id)
                .where(
                    Incident.eval_run_id == self.run_id,
                    AgentStep.kind == StepKind.LLM_CALL.value,
                    AgentStep.ok,
                )
            )
            models = Counter(m or "unknown" for m in steps)
        if not found:
            return None
        columns = [c.key for c in EvalRun.__table__.columns]
        rows = [{**{c: getattr(r, c) for c in columns}, "root_cause": rc} for r, rc in found]
        last = found[-1][0]
        header = report.Header(
            run_id=str(self.run_id),
            created_at=max(r.created_at for r, _ in found),
            git_sha=" ".join(sorted({r.git_sha or "?" for r, _ in found})),
            prompt_sha=last.prompt_sha or "?",
            model_primary=last.model_primary or "?",
            ablation=self._ablation,
            llm_calls_by_model=dict(models.most_common()),
        )
        return report.write(report.summarize(header, rows), rows)


def _since(incident: Incident, moment: datetime | None) -> float | None:
    return round((moment - incident.received_at).total_seconds(), 3) if moment else None


def plan(scenarios: list[str], attempts: int, done: set[tuple[str, int]]) -> list[tuple[str, int]]:
    """Round by round, so that a run that stops early still covers every scenario."""
    return [(s, a) for a in range(1, attempts + 1) for s in scenarios if (s, a) not in done]


async def main(argv: list[str] | None = None) -> int:
    """Returns 0 when complete, 3 when stopped early by the daily LLM limit."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenarios", default="all", help="all, or ids separated by commas")
    parser.add_argument("--attempts", type=int, default=3)
    parser.add_argument("--smoke", action="store_true", help="5 scenarios, 1 attempt")
    parser.add_argument("--ablation", choices=["none", "no_rag", "single_shot"], default="none")
    parser.add_argument("--resume", type=uuid.UUID, metavar="RUN_ID")
    args = parser.parse_args(argv)

    known = all_scenarios()
    if args.smoke:
        scenarios, attempts = SMOKE, 1
    else:
        scenarios = list(known) if args.scenarios == "all" else args.scenarios.split(",")
        attempts = args.attempts
    if unknown := [s for s in scenarios if s not in known]:
        parser.error(f"unknown scenarios: {', '.join(unknown)}")

    config = agent_config()
    if not config["auto_approve"]:
        print("OpsPilot is not in eval mode. Use `make eval`.", file=sys.stderr)
        return 2
    if args.ablation != "single_shot" and config["ablation"] != args.ablation:
        print(f"the worker runs with ablation={config['ablation']}", file=sys.stderr)
        return 2

    async with AsyncExitStack() as stack:
        postgres = await stack.enter_async_context(forward("opspilot", "postgres", 5432))
        redis_port = await stack.enter_async_context(forward("opspilot", "redis", 6379))
        alerts = await stack.enter_async_context(
            forward("monitoring", "kube-prometheus-stack-alertmanager", 9093)
        )
        url = make_url(database_url()).set(host="127.0.0.1", port=postgres)
        settings = Settings(
            _env_file=str(ROOT / ".env"),  # type: ignore[call-arg]
            database_url=url.render_as_string(hide_password=False),
            redis_url=f"redis://127.0.0.1:{redis_port}/0",
        )
        engine = make_engine(settings)
        redis = make_redis(settings)
        run_id = args.resume or uuid.uuid4()
        runner = Runner(
            make_sessions(engine),
            redis,
            f"http://127.0.0.1:{alerts}",
            settings,
            config,
            run_id,
            args.ablation,
        )
        todo = plan(scenarios, attempts, await runner.done())
        say(f"run {run_id}: {len(todo)} attempts, model {config['llm_primary_model']}")
        status = 0
        if args.ablation == "single_shot":
            kubectl("-n", "opspilot", "scale", "deploy/opspilot-worker", "--replicas=0")
        try:
            for number, (name, attempt) in enumerate(todo, start=1):
                left = await runner.budget_left()
                if args.ablation != "single_shot" and left < MIN_CALLS_LEFT:
                    say(f"only {left} LLM calls left today; continue with --resume {run_id}")
                    status = 3
                    break
                await runner.pace()
                say(f"[{number}/{len(todo)}] {name} #{attempt} ({left} LLM calls left)")
                await runner.attempt(known[name], attempt)
                await runner.write_report()
        finally:
            if args.ablation == "single_shot":
                kubectl("-n", "opspilot", "scale", "deploy/opspilot-worker", "--replicas=1")
            path = await runner.write_report()
            say(f"report: {path}")
            await redis.aclose()
            await engine.dispose()
        await asyncio.to_thread(reset)
    if path:
        print(path.read_text(encoding="utf-8").split("## Failures")[0])
    return status


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
