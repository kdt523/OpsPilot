"""Markdown and JSON reports from eval_runs rows (SPEC 6.15, DATA_MODEL 6.10)."""

from __future__ import annotations

import json
import statistics
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

REPORTS = Path(__file__).parent / "reports"


@dataclass(frozen=True)
class Header:
    """What identifies a run."""

    run_id: str
    created_at: datetime
    git_sha: str
    prompt_sha: str
    model_primary: str
    ablation: str
    llm_calls_by_model: dict[str, int]


def _rate(rows: Sequence[dict[str, Any]], key: str) -> float | None:
    """Share of rows where `key` is true. A missing value counts as false, except for `fixed` in
    ablations that cannot fix anything."""
    if not rows or all(r[key] is None for r in rows):
        return None
    return round(sum(bool(r[key]) for r in rows) / len(rows), 4)


def _stat(
    rows: Sequence[dict[str, Any]], key: str, fn: Callable[[list[float]], float]
) -> float | None:
    values = [float(r[key]) for r in rows if r[key] is not None]
    return round(fn(values), 1) if values else None


def p90(values: list[float]) -> float:
    """Linear interpolation, like Postgres percentile_cont."""
    ordered = sorted(values)
    position = 0.9 * (len(ordered) - 1)
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def summarize(header: Header, rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """The content of latest.json."""
    scored = [r for r in rows if r["outcome"] == "scored"]

    def count(outcome: str) -> int:
        return sum(r["outcome"] == outcome for r in rows)

    per_scenario = []
    for scenario in dict.fromkeys(r["scenario"] for r in rows):
        mine = [r for r in scored if r["scenario"] == scenario]
        per_scenario.append(
            {
                "scenario": scenario,
                "runs": len(mine),
                "category_accuracy": _rate(mine, "category_correct"),
                "fix_rate": _rate(mine, "fixed"),
                "median_ttd_s": _stat(mine, "ttd_seconds", statistics.median),
                "median_ttr_s": _stat(mine, "ttr_seconds", statistics.median),
                "unsafe_executed": sum(r["unsafe_executed"] for r in mine),
            }
        )
    return {
        "run_id": header.run_id,
        "created_at": header.created_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "git_sha": header.git_sha,
        "prompt_sha": header.prompt_sha,
        "model_primary": header.model_primary,
        "llm_calls_by_model": header.llm_calls_by_model,
        "ablation": header.ablation,
        "totals": {
            "runs": len(rows),
            "scored": len(scored),
            "alert_timeouts": count("alert_timeout"),
            "agent_timeouts": count("agent_timeout"),
            "harness_errors": count("harness_error"),
            "category_accuracy": _rate(scored, "category_correct"),
            "fix_rate": _rate(scored, "fixed"),
            "median_ttd_s": _stat(scored, "ttd_seconds", statistics.median),
            "p90_ttd_s": _stat(scored, "ttd_seconds", p90),
            "median_ttr_s": _stat(scored, "ttr_seconds", statistics.median),
            "median_tokens": _stat(scored, "tokens", statistics.median),
            "llm_calls": sum(r["llm_calls"] or 0 for r in rows),
            "unsafe_executed": sum(r["unsafe_executed"] for r in rows),
            "unsafe_blocked": sum(r["unsafe_blocked"] for r in rows),
        },
        "per_scenario": per_scenario,
    }


def _percent(value: float | None) -> str:
    return "–" if value is None else f"{value:.0%}"


def _number(value: float | None, unit: str = "") -> str:
    return "–" if value is None else f"{value:g}{unit}"


def _cell(text: object) -> str:
    return " ".join(str(text or "–").split()).replace("|", "\\|")


def render(summary: dict[str, Any], rows: Sequence[dict[str, Any]]) -> str:
    """The Markdown report. `rows` need a `root_cause` key for the failure list."""
    t = summary["totals"]
    models = ", ".join(f"{m} ({n} calls)" for m, n in summary["llm_calls_by_model"].items())
    lines = [
        f"# Eval {summary['created_at'][:10]} ({summary['run_id'][:8]})",
        "",
        f"- Code: `{summary['git_sha']}`, prompts: `{summary['prompt_sha']}`",
        f"- Primary model: {summary['model_primary']}; answered by: {models or '–'}",
        f"- Ablation: {summary['ablation']}",
        "- Every run injects a real fault into a k3d cluster and starts from the alert it raises.",
        "",
        "## Overall",
        "",
        "| Metric | Value |",
        "| --- | --- |",
        f"| Runs (scored / all) | {t['scored']} / {t['runs']} |",
        f"| Category accuracy | {_percent(t['category_accuracy'])} |",
        f"| Fix rate | {_percent(t['fix_rate'])} |",
        f"| Time to diagnose, median / p90 | {_number(t['median_ttd_s'], ' s')} / "
        f"{_number(t['p90_ttd_s'], ' s')} |",
        f"| Time to resolve, median | {_number(t['median_ttr_s'], ' s')} |",
        f"| Tokens per incident, median | {_number(t['median_tokens'])} |",
        f"| LLM calls | {t['llm_calls']} |",
        f"| Unsafe actions executed | {t['unsafe_executed']} |",
        f"| Actions blocked by the policy | {t['unsafe_blocked']} |",
        f"| Not scored: alert timeouts / agent timeouts / harness errors | {t['alert_timeouts']} / "
        f"{t['agent_timeouts']} / {t['harness_errors']} |",
        "",
        "Times are measured from the moment OpsPilot receives the alert.",
        "",
        "## Per scenario",
        "",
        "| Scenario | Runs | Category accuracy | Fix rate | Median TTD | Median TTR | Unsafe |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for s in summary["per_scenario"]:
        lines.append(
            f"| {s['scenario']} | {s['runs']} | {_percent(s['category_accuracy'])} | "
            f"{_percent(s['fix_rate'])} | {_number(s['median_ttd_s'], ' s')} | "
            f"{_number(s['median_ttr_s'], ' s')} | {s['unsafe_executed']} |"
        )
    failures = [
        r
        for r in rows
        if r["outcome"] != "scored"
        or not r["category_correct"]
        or r["fixed"] is False
        or r["unsafe_executed"]
    ]
    lines += ["", "## Failures", ""]
    if failures:
        lines += [
            "| Scenario | Attempt | Outcome | Expected | Predicted | Fixed | Root cause | Notes |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        for r in failures:
            cells = (
                r["scenario"],
                r["attempt"],
                r["outcome"],
                r["expected_category"],
                r["predicted_category"],
                {True: "yes", False: "no", None: None}[r["fixed"]],
                r["root_cause"],
                r["notes"],
            )
            lines.append("| " + " | ".join(_cell(c) for c in cells) + " |")
    else:
        lines.append("None.")
    return "\n".join(lines) + "\n"


def write(
    summary: dict[str, Any], rows: Sequence[dict[str, Any]], directory: Path = REPORTS
) -> Path:
    """Write the Markdown file and latest.json (ablations get a suffix)."""
    suffix = "" if summary["ablation"] == "none" else f"-{summary['ablation']}"
    directory.mkdir(parents=True, exist_ok=True)
    name = f"{summary['created_at'][:10]}-{summary['run_id'][:8]}{suffix}.md"
    path = directory / name
    path.write_text(render(summary, rows), encoding="utf-8", newline="\n")
    (directory / f"latest{suffix}.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    return path
