"""Worker process: investigations, approved actions and housekeeping (F3, F14, F26)."""

from __future__ import annotations

import asyncio
import os
import signal
import threading
import time
import uuid
from collections.abc import Awaitable, Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import structlog
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from redis.exceptions import RedisError
from sqlalchemy import func, select, text, update

from app import metrics, queue
from app.actions.flow import Flow, build_flow
from app.actions.policy import load_policy
from app.agent.loop import Investigator
from app.config import Settings, get_settings
from app.db.enums import TERMINAL_STATUSES, EscalationReason, IncidentStatus
from app.db.models import Incident
from app.db.session import Sessions, is_unavailable, make_engine, make_sessions
from app.db.transitions import transition
from app.embeddings import make_embedder
from app.housekeeping import EVERY_S as HOUSEKEEPING_EVERY_S
from app.housekeeping import Housekeeping
from app.llm.factory import build_llm
from app.logging import configure_logging, get_logger
from app.tools.k8s_read import ClusterReader, k8s_tools
from app.tools.metrics import metrics_tool
from app.tools.probe import probe_tool
from app.tools.registry import ToolRegistry
from app.tools.runbooks import KnowledgeBase, runbooks_tool

log = get_logger(__name__)

MAX_CONCURRENT_INVESTIGATIONS = 2
MAX_CONCURRENT_DECISIONS = 4
MAX_ATTEMPTS = 2
RECLAIM_IDLE_MS = 300_000
RECLAIM_EVERY_S = 60
GAUGES_EVERY_S = 30
RETRY_S = 5
SHUTDOWN_GRACE_S = 25
OPS_PORT = 9000
OPEN = [s.value for s in IncidentStatus if s not in TERMINAL_STATUSES]


Handler = Callable[[queue.Message, bool], Awaitable[None]]


class Worker:
    """Stream consumer with bounded concurrency, crash recovery and graceful shutdown."""

    def __init__(
        self,
        sessions: Sessions,
        redis: Any,
        investigate: Callable[[uuid.UUID], Awaitable[None]],
        flow: Flow,
        consumer: str,
        prepare: Callable[[], Awaitable[Any]] | None = None,
        housekeep: Callable[[], Awaitable[Any]] | None = None,
    ) -> None:
        self._sessions = sessions
        self._redis = redis
        self._investigate = investigate
        self._flow = flow
        self._consumer = consumer
        self._prepare = prepare
        self._housekeep = housekeep
        self._slots = asyncio.Semaphore(MAX_CONCURRENT_INVESTIGATIONS)
        self._decision_slots = asyncio.Semaphore(MAX_CONCURRENT_DECISIONS)
        self._running: set[asyncio.Task[None]] = set()
        self._incidents: set[uuid.UUID] = set()  # being investigated by this process
        self.stopping = asyncio.Event()
        self.heartbeat = time.monotonic()

    # ── one message ──

    async def handle(self, message: queue.Message, reclaimed: bool = False) -> None:
        """Process one `incidents` message and acknowledge it unless it must be retried."""
        message_id, fields = message
        try:
            incident_id = uuid.UUID(fields.get("incident_id", ""))
        except ValueError:
            log.error("bad_message", message_id=message_id)
            await queue.ack(self._redis, queue.INCIDENTS, message_id)
            return
        with structlog.contextvars.bound_contextvars(incident_id=str(incident_id)):
            holder = await queue.acquire_lock(self._redis, incident_id, self._consumer)
            if holder is not None:
                stale = holder == self._consumer and incident_id not in self._incidents
                if not stale:
                    # A reclaimed message whose lock is held may belong to a crashed pod: keep it
                    # pending so it is retried once the lock expires. Otherwise it is a duplicate.
                    if not reclaimed:
                        await queue.ack(self._redis, queue.INCIDENTS, message_id)
                    log.info("incident_locked", holder=holder, reclaimed=reclaimed)
                    return
                log.info("taking_over_own_lock")  # our container restarted mid-investigation
            self._incidents.add(incident_id)
            done = False
            try:
                done = await self._process(incident_id, reclaimed)
            finally:
                self._incidents.discard(incident_id)
                if done:
                    await queue.ack(self._redis, queue.INCIDENTS, message_id)
                await queue.release_lock(self._redis, incident_id, self._consumer)

    async def _process(self, incident_id: uuid.UUID, reclaimed: bool) -> bool:
        """Run the investigation. Returns False when the message should be retried later."""
        try:
            if not await self._start(incident_id, reclaimed):
                if reclaimed:
                    await self._flow.resume(incident_id, verifying=True)
                return True
            await self._investigate(incident_id)
        except Exception as exc:
            if is_unavailable(exc):
                log.error("database_unavailable", error=type(exc).__name__)
                return False
            log.exception("investigation_failed")
            try:
                await self._flow.escalate(
                    incident_id, EscalationReason.INTERNAL_ERROR, type(exc).__name__
                )
            except Exception:
                log.exception("escalation_failed")
                return False
        return True

    async def handle_decision(self, message: queue.Message, reclaimed: bool = False) -> None:
        """Process one `actions_approved` message."""
        message_id, fields = message
        try:
            action_id = uuid.UUID(fields.get("action_id", ""))
        except ValueError:
            log.error("bad_message", message_id=message_id)
        else:
            try:
                await self._flow.on_decision(action_id)
            except Exception as exc:
                if is_unavailable(exc):
                    log.error("database_unavailable", error=type(exc).__name__)
                    return  # stays pending and is reclaimed
                # Housekeeping escalates the incident if it stays where it is.
                log.exception("decision_failed", action_id=str(action_id))
        await queue.ack(self._redis, queue.ACTIONS_APPROVED, message_id)

    async def _start(self, incident_id: uuid.UUID, reclaimed: bool) -> bool:
        """Move to `investigating`, or decide that there is nothing to do.

        Only a reclaimed message may resume an `investigating` incident: its worker crashed.
        """
        async with self._sessions() as session:
            incident = await session.get(Incident, incident_id)
            if incident is None:
                log.info("incident_missing")
                return False
            crashed = reclaimed and incident.status == IncidentStatus.INVESTIGATING
            if crashed and incident.investigation_attempts >= MAX_ATTEMPTS:
                await self._flow.escalate(
                    incident_id, EscalationReason.INTERNAL_ERROR, "crash_loop"
                )
                return False
            if incident.status != IncidentStatus.RECEIVED and not crashed:
                log.info("already_processed", status=incident.status)
                return False
            if not crashed:
                await transition(session, incident, IncidentStatus.INVESTIGATING)
            await session.execute(
                update(Incident)
                .where(Incident.id == incident_id)
                .values(investigation_attempts=Incident.investigation_attempts + 1)
            )
            await session.commit()
        return True

    # ── loops ──

    async def consume(self) -> None:
        """Read new incidents while there is a free slot."""
        await self._consume(queue.INCIDENTS, self._slots, self.handle)

    async def consume_decisions(self) -> None:
        """Approvals have their own slots: a click must not wait for two investigations."""
        await self._consume(queue.ACTIONS_APPROVED, self._decision_slots, self.handle_decision)

    async def _consume(self, stream: str, slots: asyncio.Semaphore, handler: Handler) -> None:
        while not self.stopping.is_set():
            await slots.acquire()
            message = None
            try:
                # Take nothing from the queue while Postgres is down; _supervise retries.
                async with self._sessions() as session:
                    await session.execute(text("SELECT 1"))
                message = await self._until_stopped(
                    queue.read_one(self._redis, stream, self._consumer)
                )
                self.heartbeat = time.monotonic()
            finally:
                if message is None:
                    slots.release()
            if message is not None:
                self._spawn(message, False, slots, handler)

    async def reclaim_loop(self) -> None:
        """Crash recovery: pick up messages nobody acknowledged for 5 minutes."""
        streams: tuple[tuple[str, asyncio.Semaphore, Handler], ...] = (
            (queue.INCIDENTS, self._slots, self.handle),
            (queue.ACTIONS_APPROVED, self._decision_slots, self.handle_decision),
        )
        while not self.stopping.is_set():
            for stream, slots, handler in streams:
                for message in await queue.reclaim(
                    self._redis, stream, self._consumer, RECLAIM_IDLE_MS
                ):
                    log.warning("message_reclaimed", stream=stream, message_id=message[0])
                    await slots.acquire()
                    if self.stopping.is_set():
                        slots.release()
                        return
                    self._spawn(message, True, slots, handler)
            await self._sleep(RECLAIM_EVERY_S)

    async def housekeeping_loop(self) -> None:
        """Expire approvals, escalate stuck incidents, apply retention."""
        while not self.stopping.is_set():
            if self._housekeep is not None:
                try:
                    await self._housekeep()
                except Exception as exc:
                    if isinstance(exc, RedisError) or is_unavailable(exc):
                        raise
                    log.exception("housekeeping_failed")  # one bad incident must not stop the pod
            await self._sleep(HOUSEKEEPING_EVERY_S)

    async def gauges_loop(self) -> None:
        """Refresh queue depth and open-incident gauges."""
        while not self.stopping.is_set():
            for stream in (queue.INCIDENTS, queue.ACTIONS_APPROVED):
                metrics.queue_depth.labels(stream).set(await self._redis.xlen(stream))
            async with self._sessions() as session:
                rows = await session.execute(
                    select(Incident.status, func.count())
                    .where(Incident.status.in_(OPEN))
                    .group_by(Incident.status)
                )
                counts = {status: count for status, count in rows}
            for status in OPEN:
                metrics.open_incidents.labels(status).set(counts.get(status, 0))
            await self._sleep(GAUGES_EVERY_S)

    async def run(self) -> None:
        """Run until `stopping` is set, then let in-flight investigations finish."""
        await self._supervise("schema", self._wait_for_schema)
        await self._supervise("groups", self._ensure_groups_once)
        await self._supervise("prepare", self._prepare_once)
        loops = [
            asyncio.create_task(self._supervise(name, loop))
            for name, loop in (
                ("consume", self.consume),
                ("decisions", self.consume_decisions),
                ("reclaim", self.reclaim_loop),
                ("gauges", self.gauges_loop),
                ("housekeeping", self.housekeeping_loop),
            )
        ]
        await asyncio.gather(*loops)
        if self._running:
            log.info("draining", in_flight=len(self._running))
            _, unfinished = await asyncio.wait(self._running, timeout=SHUTDOWN_GRACE_S)
            for task in unfinished:  # stays pending in Redis; another worker reclaims it
                task.cancel()
            await asyncio.gather(*unfinished, return_exceptions=True)

    # ── helpers ──

    async def _wait_for_schema(self) -> None:
        """On a first install the migration Job runs after the pods start (docs/adr/007)."""
        while not self.stopping.is_set():
            async with self._sessions() as session:
                if await session.scalar(text("SELECT to_regclass('incidents')")) is not None:
                    return
            log.info("waiting_for_schema")
            await self._sleep(RETRY_S)

    async def _prepare_once(self) -> None:
        """Index the runbooks. The agent also works without them, so a failure is not fatal."""
        if self._prepare is None:
            return
        try:
            await self._prepare()
        except Exception as exc:
            if is_unavailable(exc):
                raise
            log.exception("prepare_failed")

    async def _ensure_groups_once(self) -> None:
        await queue.ensure_groups(self._redis)

    async def _supervise(self, name: str, loop: Callable[[], Awaitable[None]]) -> None:
        """Restart a loop after Redis or Postgres outages instead of crashing the pod."""
        while not self.stopping.is_set():
            try:
                await loop()
                return
            except Exception as exc:
                if not isinstance(exc, RedisError) and not is_unavailable(exc):
                    raise
                log.error("loop_error", loop=name, error=type(exc).__name__)
                await self._sleep(RETRY_S)
                if "NOGROUP" in str(exc):  # Redis restarted empty
                    try:
                        await queue.ensure_groups(self._redis)
                    except RedisError:
                        log.error("groups_not_recreated")

    def _spawn(
        self, message: queue.Message, reclaimed: bool, slots: asyncio.Semaphore, handler: Handler
    ) -> None:
        """Handle a message in the background; the caller has already taken a slot."""

        async def run() -> None:
            try:
                await handler(message, reclaimed)
            except Exception:
                log.exception("handler_failed", message_id=message[0])
            finally:
                slots.release()

        task = asyncio.create_task(run())
        self._running.add(task)
        task.add_done_callback(self._running.discard)

    async def _until_stopped(self, awaitable: Awaitable[Any]) -> Any:
        """Await, but return None as soon as shutdown starts."""
        work = asyncio.ensure_future(awaitable)
        stop = asyncio.create_task(self.stopping.wait())
        try:
            await asyncio.wait({work, stop}, return_when=asyncio.FIRST_COMPLETED)
            if work.done():
                return work.result()
            return None
        finally:
            stop.cancel()
            if not work.done():
                work.cancel()

    async def _sleep(self, seconds: float) -> None:
        self.heartbeat = time.monotonic()
        try:
            await asyncio.wait_for(self.stopping.wait(), timeout=seconds)
        except TimeoutError:
            pass


def serve_ops(worker: Worker, port: int = OPS_PORT) -> ThreadingHTTPServer:
    """/metrics and /healthz in a thread, so a stuck event loop is reported rather than hidden."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/metrics":
                self._reply(200, CONTENT_TYPE_LATEST, generate_latest())
            elif self.path == "/healthz":
                alive = time.monotonic() - worker.heartbeat < 3 * RECLAIM_EVERY_S
                body = b'{"ok":true}' if alive else b'{"ok":false}'
                self._reply(200 if alive else 503, "application/json", body)
            else:
                self._reply(404, "text/plain", b"not found")

        def _reply(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            """Probes every few seconds are not worth logging."""

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


async def main(settings: Settings | None = None) -> None:
    """Wire the dependencies together and run until SIGTERM."""
    settings = settings or get_settings()
    configure_logging()
    engine = make_engine(settings)
    sessions = make_sessions(engine)
    redis = queue.make_redis(settings)
    namespaces = settings.target_namespace_list
    cluster = ClusterReader.from_environment(namespaces)
    knowledge = KnowledgeBase(sessions, make_embedder(settings), Path(settings.runbooks_dir))
    tools = ToolRegistry(
        [
            *k8s_tools(cluster),
            metrics_tool(settings.prometheus_url, namespaces),
            probe_tool(settings.probe_url, namespaces),
            *([] if settings.ablation == "no_rag" else [runbooks_tool(knowledge)]),
        ]
    )
    policy = load_policy()  # an invalid policy stops the worker right here
    flow = build_flow(sessions, settings, policy, cluster)
    llm = build_llm(settings, redis)
    investigator = Investigator(sessions, settings, llm, tools, cluster, flow)
    housekeeping = Housekeeping(sessions, redis, flow, policy.approval_timeout_minutes)
    consumer = os.environ.get("HOSTNAME") or f"worker-{uuid.uuid4().hex[:8]}"
    worker = Worker(
        sessions,
        redis,
        investigator.investigate,
        flow,
        consumer,
        knowledge.reindex,
        housekeeping.tick,
    )

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, worker.stopping.set)
        except NotImplementedError:  # Windows event loop
            signal.signal(sig, lambda *_: loop.call_soon_threadsafe(worker.stopping.set))
    server = serve_ops(worker)
    log.info("worker_started", consumer=consumer, llm_mode=settings.llm_mode)
    try:
        await worker.run()
    finally:
        server.shutdown()
        await redis.aclose()
        await engine.dispose()
        log.info("worker_stopped")


if __name__ == "__main__":
    asyncio.run(main())
