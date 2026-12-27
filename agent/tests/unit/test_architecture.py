"""Rules that keep the safety model honest, checked on the source tree."""

import re
from pathlib import Path

from app.db.enums import TERMINAL_STATUSES, IncidentStatus
from app.db.transitions import ALLOWED, EXCERPT_LIMIT, excerpt

APP = Path(__file__).parents[2] / "app"


def offenders(pattern: str, allowed: set[str]) -> list[str]:
    return [
        str(path.relative_to(APP))
        for path in APP.rglob("*.py")
        if path.name not in allowed and re.search(pattern, path.read_text(encoding="utf-8"))
    ]


def test_only_transitions_changes_incident_status() -> None:
    bulk = r"update\(Incident\)(?:(?!update\().)*?values\([^)]*\bstatus\s*="
    assert offenders(rf"\bincident\.status\s*=(?!=)|(?s:{bulk})", set()) == [
        str(Path("db/transitions.py"))
    ]


def test_only_flow_imports_the_executor() -> None:
    assert offenders(r"import.*\bexecutor\b|actions\.executor", {"flow.py", "executor.py"}) == []


def test_environment_is_read_only_through_settings() -> None:
    # main_worker reads HOSTNAME, which Kubernetes sets and which is not configuration.
    assert offenders(r"os\.(environ|getenv)", {"config.py", "main_worker.py"}) == []


def test_state_machine_is_complete() -> None:
    assert set(ALLOWED) == set(IncidentStatus)
    for status, targets in ALLOWED.items():
        assert (not targets) == (status in TERMINAL_STATUSES)
        if targets:
            assert IncidentStatus.ESCALATED in targets


def test_excerpt_fits_the_column() -> None:
    assert excerpt(None) is None and excerpt("x") == "x"
    long = excerpt("x" * 9000)
    assert long is not None and len(long) <= EXCERPT_LIMIT and long.endswith("chars]")
