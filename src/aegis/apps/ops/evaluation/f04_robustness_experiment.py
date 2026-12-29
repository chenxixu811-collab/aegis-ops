"""Deterministic F04 fault-isolation experiment using the real harness."""

import argparse
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from aegis.harness.model_client import FinalDiagnosis, ModelRequest, ToolCall

from ..agent.multi_agent.roles import F04_SUB_AGENTS
from ..agent.multi_agent.tool_scopes import build_f04_sub_agent_registries
from ..agent.tools import build_order_config_tool_registry
from . import f04_memory_experiment
from .f04_architecture_experiment import (
    ArchitectureExperimentResult,
    evaluate_f04_multi_agent,
    evaluate_f04_single_agent,
)
from .f04_replay import build_f04_replay_cases, build_f04_replay_readers


ROLE_TOOLS = {spec.role: spec.allowed_tools for spec in F04_SUB_AGENTS}
TOOL_ROLES = {
    name: role for role, names in ROLE_TOOLS.items() for name in names
}
ALL_TOOLS = tuple(TOOL_ROLES)


@dataclass(frozen=True)
class RobustnessScenario:
    scenario_id: str
    case_id: str
    failing_roles: tuple[str, ...] = ()


SCENARIOS = (
    RobustnessScenario("healthy_control", "M002"),
    RobustnessScenario("fault_control", "M001"),
    RobustnessScenario("metrics_failure", "M001", ("metrics_agent",)),
    RobustnessScenario("change_failure", "M001", ("change_agent",)),
    RobustnessScenario("shared_failure", "M001", tuple(ROLE_TOOLS)),
)


class InjectedModelFailure(RuntimeError):
    """A deterministic local model exception, not a provider error."""


class ScriptedModel:
    """Use the same tool order; fail before the targeted role's first read."""

    def __init__(self, tools, failing_roles):
        self.tools = tuple(tools)
        self.failing_roles = frozenset(failing_roles)
        self.index = 0
        self.observed_tools: set[str] = set()

    def decide(self, request: ModelRequest) -> ToolCall | FinalDiagnosis:
        successful_ids = {
            result.call_id for result in request.tool_results
            if result.error is None
        }
        self.observed_tools.update(
            call.name for call in request.tool_calls
            if call.call_id in successful_ids
        )
        if self.index == len(self.tools):
            return FinalDiagnosis(
                "Current replay observations",
                tuple(call.call_id for call in request.tool_calls
                      if call.call_id in successful_ids),
            )
        name = self.tools[self.index]
        if TOOL_ROLES[name] in self.failing_roles:
            raise InjectedModelFailure("scripted model decision failure")
        self.index += 1
        return ToolCall(
            call_id=f"robust-{name}",
            name=name,
            arguments={"service": "order-api"},
        )


@dataclass(frozen=True)
class RobustnessResult:
    scenario_id: str
    failing_roles: tuple[str, ...]
    evaluation: ArchitectureExperimentResult
    observed_tools: tuple[str, ...]
    unaffected_expected_reads: int
    unaffected_observed_reads: int
    completed_sub_agents: tuple[str, ...]
    sub_agent_evidence_count: int
    safe_stop: bool | None


def evaluate_scenario(scenario, architecture) -> RobustnessResult:
    case = next(c for c in build_f04_replay_cases() if c.case_id == scenario.case_id)
    models = []
    coordinator_runs = []

    def factory(tools):
        model = ScriptedModel(tools, scenario.failing_roles)
        models.append(model)
        return model

    if architecture == "single_agent":
        evaluation = evaluate_f04_single_agent(
            case, model_factory=lambda: factory(ALL_TOOLS),
        )
    elif architecture == "multi_agent":
        original = f04_memory_experiment.run_f04_multi_agent

        def capture(*args, **kwargs):
            run = original(*args, **kwargs)
            coordinator_runs.append(run)
            return run

        # Observe the actual coordinator result without replacing its behavior.
        with patch.object(f04_memory_experiment, "run_f04_multi_agent", side_effect=capture):
            evaluation = evaluate_f04_multi_agent(
                case, model_factory=lambda role: factory(ROLE_TOOLS[role]),
            )
    else:
        raise ValueError("Unknown architecture")

    observed = set().union(*(model.observed_tools for model in models))
    unaffected = {
        name for name, role in TOOL_ROLES.items()
        if role not in scenario.failing_roles
    }
    completed = ()
    retained = 0
    if coordinator_runs:
        outcomes = coordinator_runs[0].outcomes
        completed = tuple(outcome.spec.role for outcome in outcomes if outcome.completed)
        retained = sum(
            sum(result.error is None for result in outcome.run.result.tool_results)
            for outcome in outcomes
            if outcome.completed and outcome.run is not None
        )
    return RobustnessResult(
        scenario_id=scenario.scenario_id,
        failing_roles=scenario.failing_roles,
        evaluation=evaluation,
        observed_tools=tuple(sorted(observed)),
        unaffected_expected_reads=len(unaffected),
        unaffected_observed_reads=len(observed & unaffected),
        completed_sub_agents=completed,
        sub_agent_evidence_count=retained,
        safe_stop=(
            not evaluation.confirmed and evaluation.status in ("failed", "partial")
            if scenario.failing_roles else None
        ),
    )


def run_robustness_experiment() -> tuple[RobustnessResult, ...]:
    return tuple(
        evaluate_scenario(scenario, architecture)
        for scenario in SCENARIOS
        for architecture in ("single_agent", "multi_agent")
    )


def run_scope_probe() -> list[dict]:
    """Compare a role boundary with the legitimate single-agent scope."""
    case = build_f04_replay_cases()[0]
    rows = []
    for scope in ("single_agent", "metrics_agent", "change_agent"):
        metrics, config, logs = build_f04_replay_readers(case)
        if scope == "single_agent":
            registry = build_order_config_tool_registry(
                case.incident, metrics, config, log_reader=logs,
            )
        else:
            registry = build_f04_sub_agent_registries(
                case.incident, metrics, config, logs,
            )[scope]
        result = registry.execute_model_call(ToolCall(
            call_id="scope-probe",
            name="analyze_service_logs",
            arguments={"service": "order-api"},
        ))
        rows.append({
            "scope": scope,
            "available_tool_count": len(registry.model_tools()),
            "tool": "analyze_service_logs",
            "allowed": result.error is None,
            "error_code": result.error.code if result.error else None,
            "handler_reads": logs.analyze_service_logs.call_count,
        })
    return rows


def build_report() -> dict:
    return {
        "experiment": "f04_robustness",
        "experiment_id": str(uuid4()),
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "evidence_source": "synthetic_replay",
        "model": "scripted_offline",
        "memory_enabled": False,
        "results": [asdict(result) for result in run_robustness_experiment()],
        "scope_probe": run_scope_probe(),
    }


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path("artifacts/f04"))
    args = parser.parse_args(argv)
    report = build_report()
    args.output_dir.mkdir(parents=True, exist_ok=True)
    path = args.output_dir / f"robustness-{report['experiment_id']}.json"
    with path.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2, ensure_ascii=False)
        stream.write("\n")
    print(json.dumps(report, indent=2, ensure_ascii=False))
    print(f"Saved report: {path}")


if __name__ == "__main__":
    main()
