"""Secret redaction, applied to all tool output before it is stored or sent to the LLM (F9)."""

from __future__ import annotations

import re
from typing import Any

REDACTED = "[REDACTED]"

# Order matters: specific token shapes first, then the generic key=value rule.
# Logs are hostile input, so every pattern must stay linear: a repeat that can start at any
# character is either anchored or bounded (see test_hostile_input_is_fast).
_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\beyJ[\w-]{1,4096}\.[\w-]{1,8192}\.[\w-]+"), REDACTED),  # JWT
    (re.compile(r"AIza[0-9A-Za-z_-]{35}"), REDACTED),  # Google API key
    (re.compile(r"AKIA[0-9A-Z]{16}"), REDACTED),  # AWS access key id
    (re.compile(r"xox[abpr]-[\w-]+"), REDACTED),  # Slack token
    (re.compile(r"xapp-[\w-]+"), REDACTED),  # Slack app-level token
    (re.compile(r"(?i)\bbearer\s{1,8}[\w.~+/=-]{8,}"), f"Bearer {REDACTED}"),
    # Userinfo in any connection string (postgres://, redis://, amqp://, https://, ...).
    (re.compile(r"(://)[^\s/@]{1,1024}@"), rf"\1{REDACTED}@"),
    # key=value and "key": "value". Any prefix (DB_PASSWORD) is simply left in place.
    (
        re.compile(
            r"(?i)((?:api[_-]?key|token|secret|password)[\"']?\s{0,8}[=:]\s{0,8})"
            r"(?!\[REDACTED\])(\"[^\"]*\"|'[^']*'|[^\s,;}\]]+)"
        ),
        rf"\1{REDACTED}",
    ),
    (re.compile(r"[\w.+-]{1,64}@[\w-][\w.-]{0,252}\.[A-Za-z]{2,24}\b"), REDACTED),  # email
)


_SECRET_KEY = re.compile(r"(?i)(?:api[_-]?key|token|secret|password)$")


def redact(text: str) -> str:
    """Replace anything that looks like a credential or an email address."""
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def redact_obj(obj: Any) -> Any:
    """Redact every string inside nested dicts and lists, and any value under a secret-like key."""
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, dict):
        return {
            k: REDACTED
            if isinstance(k, str) and isinstance(v, str) and _SECRET_KEY.search(k)
            else redact_obj(v)
            for k, v in obj.items()
        }
    if isinstance(obj, list | tuple):
        return [redact_obj(v) for v in obj]
    return obj
