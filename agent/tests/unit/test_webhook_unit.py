"""Webhook paths that must not reach the database (F1), plus error shapes."""

from typing import Any

import httpx
import pytest
from sqlalchemy.exc import OperationalError

from app.api.incidents import decode_cursor, encode_cursor
from app.config import Settings
from app.main_api import create_app
from tests.fakes import NOW, FakeRedis

HEADERS = {"Authorization": "Bearer secret"}


def payload(namespace: str = "demo", status: str = "firing") -> dict[str, Any]:
    labels = {"alertname": "PodNotHealthy", "namespace": namespace}
    return {"alerts": [{"status": status, "labels": labels, "fingerprint": "f1"}]}


class BrokenSessions:
    """Every session fails on commit; `used` tells whether the database was touched."""

    used = False

    def __call__(self) -> Any:
        self.used = True
        return self

    async def __aenter__(self) -> Any:
        return self

    async def __aexit__(self, *_: object) -> None:
        return None

    def add(self, _: Any) -> None:
        return None

    async def commit(self) -> None:
        raise OperationalError("INSERT", {}, Exception("connection refused"))


def client(
    sessions: Any, redis: FakeRedis | None = None, token: str = "secret"
) -> httpx.AsyncClient:
    settings = Settings(_env_file=None, webhook_token=token)  # type: ignore[call-arg]
    app = create_app(settings, sessions, redis or FakeRedis())
    transport = httpx.ASGITransport(app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url="http://test")


@pytest.mark.parametrize(
    ("headers", "token"),
    [
        ({}, "secret"),
        ({"Authorization": "Bearer wrong"}, "secret"),
        ({"Authorization": "secret"}, "secret"),
        ({"Authorization": "Bearer "}, ""),  # an unset token must not open the endpoint
        ({}, ""),
    ],
)
async def test_wrong_token(headers: dict[str, str], token: str) -> None:
    db = BrokenSessions()
    async with client(db, token=token) as c:
        r = await c.post("/webhooks/alertmanager", json=payload(), headers=headers)
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "unauthorized"
    assert not db.used


async def test_other_namespaces_are_ignored() -> None:
    db, redis = BrokenSessions(), FakeRedis()
    async with client(db, redis) as c:
        r = await c.post("/webhooks/alertmanager", json=payload("kube-system"), headers=HEADERS)
    assert r.status_code == 202
    assert r.json() == {"accepted": 0, "deduped": 0, "resolved_upstream": 0, "ignored": 1}
    assert not db.used and redis.data == {}


async def test_failed_insert_releases_the_dedupe_key() -> None:
    redis = FakeRedis()
    async with client(BrokenSessions(), redis) as c:
        r = await c.post("/webhooks/alertmanager", json=payload(), headers=HEADERS)
    assert r.status_code == 503
    assert r.json()["error"]["code"] == "unavailable"
    assert redis.data == {} and redis.streams == {}


async def test_redis_down_is_503() -> None:
    db, redis = BrokenSessions(), FakeRedis()
    redis.fail_on = {"set"}
    async with client(db, redis) as c:
        r = await c.post("/webhooks/alertmanager", json=payload(), headers=HEADERS)
    assert r.status_code == 503 and not db.used


async def test_bad_bodies() -> None:
    async with client(BrokenSessions()) as c:
        for body in (b"not json", b"{}", b'{"alerts":[{"status":"firing"}]}'):
            r = await c.post("/webhooks/alertmanager", content=body, headers=HEADERS)
            assert (r.status_code, r.json()["error"]["code"]) == (422, "validation_error")
        big = b" " * (1024 * 1024 + 1)
        r = await c.post("/webhooks/alertmanager", content=big, headers=HEADERS)
        assert r.status_code == 413


async def test_manual_validation_and_error_shape() -> None:
    db = BrokenSessions()
    async with client(db) as c:
        for body in (
            {"namespace": "opspilot", "deployment": "orders"},
            {"namespace": "demo", "deployment": "Bad_Name"},
            {"namespace": "demo"},
        ):
            r = await c.post("/api/incidents/manual", json=body)
            assert (r.status_code, r.json()["error"]["code"]) == (422, "validation_error")
        assert (await c.get("/api/incidents?cursor=zzz")).status_code == 422
        assert (await c.get("/api/incidents?limit=101")).status_code == 422
        assert (await c.get("/api/incidents?status=weird")).status_code == 422
        assert (await c.get("/nope")).json()["error"]["code"] == "not_found"
        assert (await c.get("/api/docs")).status_code == 404  # only served in dev mode
        assert (await c.get("/healthz")).json() == {"ok": True}
        assert "opspilot_webhook_alerts_total" in (await c.get("/metrics")).text
    assert not db.used


def test_cursor_round_trip() -> None:
    import uuid

    key = (NOW, uuid.UUID(int=7))
    assert decode_cursor(encode_cursor(*key)) == key
