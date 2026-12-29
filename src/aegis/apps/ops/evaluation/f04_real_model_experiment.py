"""Three-way F04 benchmark using real provider calls on synthetic evidence.

Run in a dedicated process; the CLI requires explicit --real authorization.
Factories are injectable for offline acceptance tests.
"""

import argparse
import json
import os
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from statistics import mean
from time import perf_counter, sleep
from uuid import uuid4

from aegis.harness.context import ContextBudget
from aegis.harness.observability import RECENT_LIMIT, recent_loop_reports

from ..agent.model_factory import (
    create_order_config_model_client, create_order_config_sub_agent_model,
)
from .f04_architecture_experiment import (
    evaluate_f04_single_agent, evaluate_f04_multi_agent,
)
from .f04_replay import build_f04_replay_cases

STRATEGIES = ("single_agent", "sequential_multi_agent", "parallel_multi_agent")
TOKEN_FIELDS = ("prompt_tokens", "completion_tokens", "total_tokens")
COUNT_FIELDS = (
    "provider_requests", "provider_responses", "provider_failures",
    "usage_reported_responses", "usage_missing_responses", "model_attempts",
    "context_budget_rejections",
)


def summarize_usage(reports, expected_roles, model_calls):
    """Keep observed partial totals distinct from complete usage coverage."""
    result = {name: sum(row[name] for row in reports) for name in COUNT_FIELDS}
    for field in TOKEN_FIELDS:
        known = [row[field] for row in reports if row[field] is not None]
        result[field] = sum(known) if known else None
    result["loop_segments"] = len(reports)
    result["telemetry_complete"] = (
        Counter(row["role"] for row in reports) == Counter(expected_roles)
        and model_calls is not None
        and result["model_attempts"] == model_calls
    )
    result["usage_complete"] = (
        result["telemetry_complete"]
        and result["provider_requests"] > 0
        and result["provider_requests"] == model_calls
        and result["provider_requests"] == result["provider_responses"]
        and result["provider_responses"] == result["usage_reported_responses"]
        and result["provider_failures"] == result["usage_missing_responses"] == 0
        and all(result[field] is not None for field in TOKEN_FIELDS)
    )
    return result


def evaluate_trial(case, strategy, repeat, *, single_factory, multi_factory):
    before = {row["loop_id"] for row in recent_loop_reports(RECENT_LIMIT)}
    started = perf_counter()
    try:
        if strategy == "single_agent":
            result = evaluate_f04_single_agent(case, model_factory=single_factory)
        else:
            result = evaluate_f04_multi_agent(
                case, model_factory=multi_factory,
                execution_mode="parallel" if strategy == "parallel_multi_agent" else "sequential",
            )
        row = asdict(result)
    except Exception as exc:
        # Preserve unexpected infrastructure failures, without inventing counts.
        row = {
            "case_id": case.case_id,
            "expected_confirmed": case.expected_confirmed,
            "confirmed": None, "status": "failed", "passed": False,
            "model_calls": None, "tool_reads": None, "cited_evidence_count": None,
            "policy_reason": None, "merge_issue": None,
            "error_types": [type(exc).__name__],
            "elapsed_seconds": perf_counter() - started,
        }
    roles = ("order_config_agent",) if strategy == "single_agent" else ("metrics_agent", "change_agent")
    reports = [
        report for report in recent_loop_reports(RECENT_LIMIT)
        if report["loop_id"] not in before
        and report["incident_id"] == str(case.incident.incident_id)
        and report["role"] in roles
    ]
    return {
        "strategy": strategy, "repeat": repeat, **row,
        "usage": summarize_usage(reports, roles, row["model_calls"]),
    }


def summarize_results(rows):
    summaries = {}
    for strategy in STRATEGIES:
        group = [row for row in rows if row["strategy"] == strategy]
        complete = [row for row in group if row["usage"]["usage_complete"]]
        summaries[strategy] = {
            "trials": len(group), "passed": sum(row["passed"] for row in group),
            "pass_rate": sum(row["passed"] for row in group) / len(group),
            "mean_elapsed_seconds_all_trials": mean(row["elapsed_seconds"] for row in group),
            "model_calls": sum(row["model_calls"] for row in group) if all(row["model_calls"] is not None for row in group) else None,
            "tool_reads": sum(row["tool_reads"] for row in group) if all(row["tool_reads"] is not None for row in group) else None,
            "observed_provider_requests": sum(row["usage"]["provider_requests"] for row in group),
            "complete_usage_trials": len(complete),
            "mean_reported_total_tokens_complete_trials": mean(row["usage"]["total_tokens"] for row in complete) if complete else None,
        }
        for field in TOKEN_FIELDS:
            known = [row["usage"][field] for row in group if row["usage"][field] is not None]
            summaries[strategy][f"observed_{field}"] = sum(known) if known else None
    return summaries


def paired_comparison(rows, baseline):
    """Compare equal case/repeat pairs, including failed trials in all-trial result."""
    by_key = {(row["case_id"], row["repeat"], row["strategy"]): row for row in rows}
    pairs = [(row, by_key[(row["case_id"], row["repeat"], "parallel_multi_agent")])
             for row in rows if row["strategy"] == baseline]
    passed = [(a, b) for a, b in pairs if a["passed"] and b["passed"]]
    def ratio(group):
        denominator = sum(b["elapsed_seconds"] for _, b in group)
        return sum(a["elapsed_seconds"] for a, _ in group) / denominator if denominator > 0 else None
    return {"total_pairs": len(pairs), "both_passed_pairs": len(passed),
            "all_trial_speedup": ratio(pairs), "both_passed_speedup": ratio(passed)}


def build_report(*, repeats=1, pause_seconds=0, model, settings=None,
                 single_factory, multi_factory):
    if type(repeats) is not int or not 1 <= repeats <= 10:
        raise ValueError("repeats must be between 1 and 10")
    if type(pause_seconds) not in (int, float) or not isfinite(pause_seconds) or not 0 <= pause_seconds <= 60:
        raise ValueError("pause_seconds must be between 0 and 60")
    cases = build_f04_replay_cases()
    rows = []
    for repeat in range(1, repeats + 1):
        for index, case in enumerate(cases):
            # Rotate order: each strategy occupies every position over three repeats.
            shift = (repeat - 1 + index) % len(STRATEGIES)
            for strategy in STRATEGIES[shift:] + STRATEGIES[:shift]:
                if rows and pause_seconds:
                    sleep(pause_seconds)
                rows.append(evaluate_trial(case, strategy, repeat,
                    single_factory=single_factory, multi_factory=multi_factory))
    return {
        "experiment": "f04_real_model_comparison", "experiment_id": str(uuid4()),
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "evidence_source": "synthetic_replay", "model": model,
        "memory_enabled": False, "repeats": repeats,
        "max_model_turns_per_trial": 6, "max_tool_calls_per_trial": 4,
        "settings": settings or {}, "results": rows,
        "summary": summarize_results(rows),
        "parallel_vs_single": paired_comparison(rows, "single_agent"),
        "parallel_vs_sequential": paired_comparison(rows, "sequential_multi_agent"),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--real", action="store_true", help="Explicitly permit billed provider calls")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--pause-seconds", type=float, default=1)
    parser.add_argument("--output-dir", type=Path, default=Path("artifacts/f04"))
    args = parser.parse_args(argv)
    if not args.real:
        parser.error("--real is required to send provider requests")
    from dotenv import load_dotenv
    load_dotenv(dotenv_path=Path(".env"), override=False)
    required = ("DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL", "DEEPSEEK_MODEL", "DEEPSEEK_TIMEOUT_SECONDS", "DEEPSEEK_MAX_RETRIES")
    missing = [key for key in required if not os.environ.get(key)]
    if missing:
        parser.error("Missing environment settings: " + ", ".join(missing))
    try:
        timeout = float(os.environ["DEEPSEEK_TIMEOUT_SECONDS"])
        retries = int(os.environ["DEEPSEEK_MAX_RETRIES"])
        budget = ContextBudget(max_estimated_tokens=int(os.environ.get("AEGIS_CONTEXT_TOKEN_BUDGET", "65536")))
        if not isfinite(timeout) or timeout <= 0 or retries < 0:
            raise ValueError
    except ValueError:
        parser.error("Invalid timeout, retries or context budget")
    report = build_report(repeats=args.repeats, pause_seconds=args.pause_seconds,
        model=os.environ["DEEPSEEK_MODEL"], settings={"sdk_timeout_seconds": timeout,
        "sdk_max_retries": retries, "context_budget": asdict(budget), "pause_seconds": args.pause_seconds},
        single_factory=create_order_config_model_client, multi_factory=create_order_config_sub_agent_model)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    path = args.output_dir / f"real-comparison-{report['experiment_id']}.json"
    with path.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write("\n")
    print(json.dumps(report, indent=2, allow_nan=False))
    print(f"Saved report: {path}")


if __name__ == "__main__":
    main()
