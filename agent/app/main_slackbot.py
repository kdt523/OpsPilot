"""Slack bot: turns button clicks into decisions (F14). It has no Kubernetes permissions."""

from __future__ import annotations

import asyncio
import signal
import uuid
from pathlib import Path
from typing import Any

from slack_bolt.adapter.socket_mode.aiohttp import AsyncSocketModeHandler
from slack_bolt.async_app import AsyncApp

from app.actions.approvals import Decision, decide
from app.config import Settings, get_settings
from app.db.models import utcnow
from app.db.session import Sessions, make_engine, make_sessions
from app.integrations.slack import APPROVE, REJECT, decision_line, with_decision
from app.logging import configure_logging, get_logger
from app.queue import make_redis

log = get_logger(__name__)

ALIVE = Path("/tmp/connected")  # its age is what the Kubernetes probes look at
ALIVE_EVERY_S = 15


class Clicks:
    """Handlers for the Approve and Reject buttons."""

    def __init__(self, sessions: Sessions, redis: Any) -> None:
        self._sessions = sessions
        self._redis = redis

    async def approve(self, ack: Any, body: dict[str, Any], client: Any) -> None:
        """Approve button."""
        await ack()
        await self._handle("approved", body, client)

    async def reject(self, ack: Any, body: dict[str, Any], client: Any) -> None:
        """Reject button."""
        await ack()
        await self._handle("rejected", body, client)

    async def _handle(self, decision: Decision, body: dict[str, Any], client: Any) -> None:
        user, channel = body["user"]["id"], body["channel"]["id"]
        decided_by = f"slack:{user}"
        action_id = uuid.UUID(body["actions"][0]["value"])
        if not await decide(self._sessions, self._redis, action_id, decision, decided_by):
            await client.chat_postEphemeral(channel=channel, user=user, text="Already decided")
            return
        message = body["message"]
        line = decision_line(decision, decided_by, utcnow())
        await client.chat_update(
            channel=channel,
            ts=message["ts"],
            text=line,
            blocks=with_decision(message["blocks"], line),
        )


def build_app(settings: Settings, clicks: Clicks) -> AsyncApp:
    """The Bolt app with both handlers registered."""
    app = AsyncApp(token=settings.slack_bot_token)
    app.action(APPROVE)(clicks.approve)
    app.action(REJECT)(clicks.reject)
    return app


async def main() -> None:
    """Run until SIGTERM."""
    settings = get_settings()
    configure_logging()
    if not (settings.slack_bot_token and settings.slack_app_token):
        raise SystemExit("OPSPILOT_SLACK_BOT_TOKEN and OPSPILOT_SLACK_APP_TOKEN are required")
    engine = make_engine(settings)
    redis = make_redis(settings)
    app = build_app(settings, Clicks(make_sessions(engine), redis))
    handler = AsyncSocketModeHandler(app, settings.slack_app_token)
    stopping = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stopping.set)
    await handler.connect_async()  # type: ignore[no-untyped-call]
    log.info("slackbot_started")
    try:
        while not stopping.is_set():
            if await handler.client.is_connected():
                await asyncio.to_thread(ALIVE.touch)
            try:
                await asyncio.wait_for(stopping.wait(), ALIVE_EVERY_S)
            except TimeoutError:
                continue
    finally:
        await handler.close_async()  # type: ignore[no-untyped-call]
        await redis.aclose()
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
