"""Compare single, sequential multi, and parallel multi agents offline.

Fixed scripted model delay is an artificial workload, not a real-provider
benchmark. The application, runtime, registries and policy remain real.
"""

import argparse
import json
from dataclasses import asdict
from datetime import datetime, timezone
from math import isfinite
from pathlib import Path
from time import sleep
from uuid import uuid4

from .f04_architecture_experiment import evaluate_f04_single_agent, evaluate_f04_multi_agent
from .f04_replay import build_f04_replay_cases
from .f04_robustness_experiment import ALL_TOOLS, ROLE_TOOLS, ScriptedModel


class DelayedScriptedModel(ScriptedModel):
    def __init__(self, tools, delay_seconds):
        super().__init__(tools, ())
        self.delay_seconds = delay_seconds

    def decide(self, request):
        sleep(self.delay_seconds)
        return super().decide(request)


def build_report(delay_seconds: float = 0.1) -> dict:
    if (
        type(delay_seconds) not in (float, int)
        or not isfinite(delay_seconds)
        or not 0 <= delay_seconds <= 5
    ):
        raise ValueError("Invalid simulated model delay")

    results = []
    for index, case in enumerate(build_f04_replay_cases()):
        strategies = ("single_agent", "sequential_multi_agent", "parallel_multi_agent")
        if index % 2:
            strategies = tuple(reversed(strategies))
        for strategy in strategies:
            if strategy == "single_agent":
                result = evaluate_f04_single_agent(
                    case, model_factory=lambda: DelayedScriptedModel(ALL_TOOLS, delay_seconds),
                )
            else:
                result = evaluate_f04_multi_agent(
                    case,
                    model_factory=lambda role: DelayedScriptedModel(ROLE_TOOLS[role], delay_seconds),
                    execution_mode="parallel" if strategy == "parallel_multi_agent" else "sequential",
                )
            results.append({"strategy": strategy, **asdict(result)})
    summaries = {}
    for strategy in ("single_agent", "sequential_multi_agent", "parallel_multi_agent"):
        rows = [row for row in results if row["strategy"] == strategy]
        summaries[strategy] = {
            "total_cases": len(rows),
            "passed": sum(row["passed"] for row in rows),
            "mean_elapsed_seconds": sum(row["elapsed_seconds"] for row in rows) / len(rows),
            "model_calls": sum(row["model_calls"] for row in rows),
            "tool_reads": sum(row["tool_reads"] for row in rows),
        }
    sequential = summaries["sequential_multi_agent"]["mean_elapsed_seconds"]
    parallel = summaries["parallel_multi_agent"]["mean_elapsed_seconds"]
    return {
        "experiment": "f04_parallel_comparison",
        "experiment_id": str(uuid4()),
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "evidence_source": "synthetic_replay",
        "model": "scripted_offline",
        "memory_enabled": False,
        "simulated_model_delay_seconds": delay_seconds,
        "results": results,
        "summary": summaries,
        "measured_parallel_speedup_vs_sequential": sequential / parallel if parallel > 0 else None,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--delay-seconds", type=float, default=0.1)
    parser.add_argument("--output-dir", type=Path, default=Path("artifacts/f04"))
    args = parser.parse_args(argv)
    report = build_report(args.delay_seconds)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    path = args.output_dir / f"parallel-{report['experiment_id']}.json"
    with path.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write("\n")
    print(json.dumps(report, indent=2, allow_nan=False))
    print(f"Saved report: {path}")


if __name__ == "__main__":
    main()
