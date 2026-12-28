"""One positive and one negative case per pattern (F9)."""

import json
import time

import pytest

from app.redact import REDACTED, redact, redact_obj
from app.tools.registry import shape

# CPU seconds. Normal is 1 to 3; a pattern that backtracks takes minutes on these inputs.
SLOW_S = 10

JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.abc-DEF_123"


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        (f"cookie {JWT} end", JWT),
        ("key AIza" + "a" * 35, "AIza" + "a" * 35),
        ("id AKIAABCDEFGHIJKLMNOP x", "AKIAABCDEFGHIJKLMNOP"),
        ("slack xoxb-123-abc", "xoxb-123-abc"),
        ("slack xapp-1-A0-abc", "xapp-1-A0-abc"),
        ("Authorization: Bearer abcdef123456", "abcdef123456"),
        ("postgresql://demo:pw@postgres-demo:5432/demo", "demo:pw"),
        ("redis://:hunter2@redis:6379/0", "hunter2"),
        ("password=hunter2", "hunter2"),
        ("DB_PASSWORD: hunter2", "hunter2"),
        ('{"api_key": "abc def"}', "abc def"),
        ("mail ops@example.com now", "ops@example.com"),
    ],
)
def test_redacts(text: str, secret: str) -> None:
    out = redact(text)
    assert secret not in out
    assert REDACTED in out


@pytest.mark.parametrize(
    "text",
    [
        "the password is required",
        "token bucket limiter",
        "eyJust a word",
        "AIzaShort",
        "AKIA123",
        "xoxo-love",
        "the bearer of news",
        "postgresql://postgres-demo:5432/demo",
        "http://order:8000/orders",
        "ghcr.io/kdt523/shop@sha256:abc",
        "max_tokens: 60000",
        "secretName: tls",
    ],
)
def test_leaves_normal_text_alone(text: str) -> None:
    assert redact(text) == text


def test_redaction_keeps_context_and_is_idempotent() -> None:
    once = redact("connect postgresql://u:p@db/x password=abc, retry")
    assert once == f"connect postgresql://{REDACTED}@db/x password={REDACTED}, retry"
    assert redact(once) == once


def test_nested_objects() -> None:
    out = redact_obj({"a": [{"b": "password=x"}, 3], "token": "raw", "n": None})
    assert out == {"a": [{"b": f"password={REDACTED}"}, 3], "token": REDACTED, "n": None}


def test_shape_keeps_first_items_and_marks_truncation() -> None:
    out = shape({"ok": True, "pods": [{"n": i, "pad": "x" * 100} for i in range(200)]})
    assert out["truncated"] is True
    assert [p["n"] for p in out["pods"]] == list(range(len(out["pods"])))
    assert 0 < len(out["pods"]) < 200


def test_shape_keeps_the_newest_log_lines() -> None:
    out = shape({"ok": True, "lines": [f"{i} " + "x" * 100 for i in range(200)]})
    assert out["truncated"] is True
    assert out["lines"][-1].startswith("199 ")


def test_shape_handles_one_huge_item_and_small_results() -> None:
    small = {"ok": True, "pods": [1]}
    assert shape(small) == small
    assert len(str(shape({"ok": True, "lines": ["x" * 50_000]}))) < 6500
    assert len(str(shape({"ok": True, "blob": "x" * 50_000}))) < 6500


@pytest.mark.parametrize(
    "unit",
    [
        "x",
        "a.",
        "a-",
        "eyJ",
        "-eyJa",
        "eyJa.",
        "token",
        "password ",
        "bearer ",
        "://a",
        "a@",
        "a@a.",
    ],
)
def test_hostile_input_is_fast(unit: str) -> None:
    """A pod controls its own logs, so no input may freeze the worker's event loop."""
    text = unit * (100_000 // len(unit))
    start = time.process_time()
    redact(text)
    assert time.process_time() - start < SLOW_S


def test_shape_is_fast_and_within_the_limit() -> None:
    start = time.process_time()
    out = shape({"ok": True, "lines": ["y" * 5_000 for _ in range(300)], "events": [1, 2]})
    assert time.process_time() - start < SLOW_S
    assert len(json.dumps(out)) <= 6000 and out["lines"] and out["events"] == [1, 2]
