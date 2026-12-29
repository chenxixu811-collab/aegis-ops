"""Agent traces and resumable checkpoints."""

import json
import sqlite3
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timezone
from typing import cast
from uuid import UUID

from pydantic import TypeAdapter

from aegis.harness.model_client import (
    ToolCall,
    ToolError,
    ToolResult,
)

from aegis.harness.memory import (
    deserialize_memory_entry,
)
from aegis.harness.runtime import AgentCheckpoint, AgentLoopResult

from ..domain import (
    MetricsBackend,
    RecoveryPlan,
    OrderPoolDiagnosis,
    OrderConfigDiagnosis,
)
from .database import connect
from .recovery_plans import _insert_recovery_plan


class AgentCheckpointConflictError(ValueError):
    """检查点已推进、已结束，或运行编号属于另一事故。"""


def save_backlog_agent_run(
    incident_id: UUID,
    run: AgentLoopResult,
    *,
    agent_run_id: UUID,
    checkpoint: AgentCheckpoint,
    plan: RecoveryPlan | None = None,
    validated_skill_ids: tuple[str, ...] | None = None,
) -> None:
    diagnosis_json = (
        json.dumps(asdict(run.diagnosis), ensure_ascii=False)
        if run.diagnosis is not None
        else None
    )
    tool_calls_json = json.dumps(
        [call.model_dump(mode="json") for call in run.tool_calls],
        ensure_ascii=False,
    )
    tool_results_json = json.dumps(
        [asdict(result) for result in run.tool_results],
        ensure_ascii=False,
    )
    validated_skill_ids_json = (
        json.dumps(validated_skill_ids) if validated_skill_ids is not None else None
    )

    with closing(connect()) as conn, conn:
        deleted = conn.execute(
            """
            DELETE FROM backlog_agent_checkpoint
            WHERE incident_id = ?
              AND agent_run_id = ?
              AND remaining_model_turns = ?
            RETURNING metrics_backend, historical_cases_json
            """,
            (
                str(incident_id),
                str(agent_run_id),
                checkpoint.remaining_model_turns,
            ),
        ).fetchone()
        if deleted is None:
            raise AgentCheckpointConflictError("Checkpoint was advanced or already finalized")

        if plan is not None:
            _insert_recovery_plan(conn, plan)

        conn.execute(
            """
            INSERT INTO backlog_agent_run (
                agent_run_id, incident_id, plan_id, status,
                diagnosis_json, tool_calls_json, tool_results_json,
                recorded_at, metrics_backend, validated_skill_ids_json,
                historical_cases_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(agent_run_id),
                str(incident_id),
                str(plan.plan_id) if plan is not None else None,
                run.status,
                diagnosis_json,
                tool_calls_json,
                tool_results_json,
                datetime.now(timezone.utc).isoformat(),
                deleted[0],
                validated_skill_ids_json,
                deleted[1],
            ),
        )


def save_backlog_agent_checkpoint(
    incident_id: UUID,
    agent_run_id: UUID,
    checkpoint: AgentCheckpoint,
    *,
    metrics_backend: MetricsBackend = "direct",
) -> None:
    calls_json = json.dumps(
        [call.model_dump(mode="json") for call in checkpoint.tool_calls],
        ensure_ascii=False,
    )
    results_json = json.dumps(
        [asdict(result) for result in checkpoint.tool_results],
        ensure_ascii=False,
    )
    historical_cases_json = json.dumps(
        [asdict(case) for case in checkpoint.historical_cases],
        ensure_ascii=False,
    )

    with closing(connect()) as conn, conn:
        result = conn.execute(
            """
            INSERT INTO backlog_agent_checkpoint (
                agent_run_id, incident_id,
                remaining_model_turns, remaining_tool_calls,
                tool_calls_json, tool_results_json, metrics_backend,
                historical_cases_json
            )
            SELECT ?, ?, ?, ?, ?, ?, ?, ?
            WHERE NOT EXISTS (
                SELECT 1 FROM backlog_agent_run WHERE agent_run_id = ?
            )
            ON CONFLICT(agent_run_id) DO UPDATE SET
                remaining_model_turns = excluded.remaining_model_turns,
                remaining_tool_calls = excluded.remaining_tool_calls,
                tool_calls_json = excluded.tool_calls_json,
                tool_results_json = excluded.tool_results_json
            WHERE backlog_agent_checkpoint.incident_id = excluded.incident_id
              AND backlog_agent_checkpoint.metrics_backend = excluded.metrics_backend
              AND backlog_agent_checkpoint.remaining_model_turns
                  > excluded.remaining_model_turns
              AND COALESCE(
                  backlog_agent_checkpoint.historical_cases_json, '[]'
              ) = excluded.historical_cases_json
            """,
            (
                str(agent_run_id),
                str(incident_id),
                checkpoint.remaining_model_turns,
                checkpoint.remaining_tool_calls,
                calls_json,
                results_json,
                metrics_backend,
                historical_cases_json,
                str(agent_run_id),
            ),
        )

        if result.rowcount != 1:
            raise AgentCheckpointConflictError(
                "Agent run is finalized, its incident or backend differs, "
                "or its checkpoint did not advance"
            )


def find_backlog_agent_checkpoint(
    incident_id: UUID,
    agent_run_id: UUID,
) -> AgentCheckpoint | None:
    stored = find_backlog_agent_checkpoint_with_backend(incident_id, agent_run_id)
    return stored[0] if stored is not None else None


def find_backlog_agent_checkpoint_with_backend(
    incident_id: UUID,
    agent_run_id: UUID,
) -> tuple[AgentCheckpoint, MetricsBackend] | None:
    with closing(connect()) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT remaining_model_turns, remaining_tool_calls,
                tool_calls_json, tool_results_json, metrics_backend,
                historical_cases_json
            FROM backlog_agent_checkpoint
            WHERE incident_id = ? AND agent_run_id = ?
            """,
            (str(incident_id), str(agent_run_id)),
        ).fetchone()

    if row is None:
        return None

    tool_calls = tuple(
        ToolCall.model_validate(call)
        for call in json.loads(row["tool_calls_json"])
    )
    tool_results = tuple(
        ToolResult(
            call_id=result["call_id"],
            output=result["output"],
            error=(
                ToolError(**result["error"])
                if result["error"] is not None
                else None
            ),
        )
        for result in json.loads(row["tool_results_json"])
    )

    checkpoint = AgentCheckpoint(
        remaining_model_turns=row["remaining_model_turns"],
        remaining_tool_calls=row["remaining_tool_calls"],
        tool_calls=tool_calls,
        tool_results=tool_results,
        historical_cases=tuple(
            deserialize_memory_entry(case)
            for case in json.loads(
                row["historical_cases_json"] or "[]"
            )
        ),
    )
    return checkpoint, cast(MetricsBackend, row["metrics_backend"])


def find_backlog_agent_trace(
    incident_id: UUID, agent_run_id: UUID
) -> dict[str, object] | None:
    with closing(connect()) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT incident_id, agent_run_id, plan_id, status, recorded_at,
                   diagnosis_json, tool_calls_json, tool_results_json,
                   NULL AS remaining_model_turns, NULL AS remaining_tool_calls,
                   metrics_backend, validated_skill_ids_json,
                   historical_cases_json
            FROM backlog_agent_run
            WHERE incident_id = :incident_id AND agent_run_id = :agent_run_id
            UNION ALL
            SELECT incident_id, agent_run_id, NULL, 'in_progress', NULL,
                   NULL, tool_calls_json, tool_results_json,
                   remaining_model_turns, remaining_tool_calls, metrics_backend,
                   NULL AS validated_skill_ids_json,
                   historical_cases_json
            FROM backlog_agent_checkpoint
            WHERE incident_id = :incident_id AND agent_run_id = :agent_run_id
            """,
            {"incident_id": str(incident_id), "agent_run_id": str(agent_run_id)},
        ).fetchone()

    if row is None:
        return None

    trace = dict(row)
    for field in (
        "diagnosis",
        "tool_calls",
        "tool_results",
        "validated_skill_ids",
        "historical_cases",
    ):
        payload = trace.pop(f"{field}_json")
        trace[field] = (
            json.loads(payload)
            if payload is not None
            else None
        )
    return trace

def save_order_agent_run(
    incident_id: UUID,
    run: AgentLoopResult,
    *,
    agent_run_id: UUID,
    validated_skill_ids: tuple[str, ...],
    verified_diagnosis: OrderPoolDiagnosis | None,
) -> None:
    """保存 F02 Agent 的完整调查记录。"""

    diagnosis_json = (
        json.dumps(asdict(run.diagnosis), ensure_ascii=False)
        if run.diagnosis is not None
        else None
    )

    verified_json = None

    if verified_diagnosis is not None:
        payload = asdict(verified_diagnosis)

        payload["incident_id"] = str(
            verified_diagnosis.incident_id
        )

        payload["verified_at"] = (
            verified_diagnosis.verified_at.isoformat()
        )

        verified_json = json.dumps(
            payload,
            ensure_ascii=False,
        )

    tool_calls_json = json.dumps(
        [
            call.model_dump(mode="json")
            for call in run.tool_calls
        ],
        ensure_ascii=False,
    )

    tool_results_json = json.dumps(
        [asdict(result) for result in run.tool_results],
        ensure_ascii=False,
    )

    skill_ids_json = json.dumps(validated_skill_ids)

    with closing(connect()) as conn, conn:
        conn.execute(
            """
            INSERT INTO order_agent_run (
                agent_run_id,
                incident_id,
                status,
                diagnosis_json,
                verified_diagnosis_json,
                tool_calls_json,
                tool_results_json,
                validated_skill_ids_json,
                recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(agent_run_id),
                str(incident_id),
                run.status,
                diagnosis_json,
                verified_json,
                tool_calls_json,
                tool_results_json,
                skill_ids_json,
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        
def find_order_agent_trace(
    incident_id: UUID,
    agent_run_id: UUID,
) -> dict[str, object] | None:
    """查询指定事故下的 F02 Agent 调查记录。"""

    with closing(connect()) as conn:
        conn.row_factory = sqlite3.Row

        row = conn.execute(
            """
            SELECT *
            FROM order_agent_run
            WHERE incident_id = ?
              AND agent_run_id = ?
            """,
            (
                str(incident_id),
                str(agent_run_id),
            ),
        ).fetchone()

    if row is None:
        return None

    trace = dict(row)

    for field in (
        "diagnosis",
        "verified_diagnosis",
        "tool_calls",
        "tool_results",
        "validated_skill_ids",
    ):
        payload = trace.pop(f"{field}_json")

        trace[field] = (
            json.loads(payload)
            if payload is not None
            else None
        )

    trace["confirmed"] = (
        trace["verified_diagnosis"] is not None
    )

    return trace

def save_order_config_agent_run(
    incident_id: UUID,
    run: AgentLoopResult,
    *,
    agent_run_id: UUID,
    validated_skill_ids: tuple[str, ...],
    verified_diagnosis: OrderConfigDiagnosis | None,
) -> None:
    """Persist one F04 trace, including unconfirmed investigations."""
    if validated_skill_ids != ("f04",):
        raise ValueError("F04 trace requires validated F04 skill")
    if verified_diagnosis is not None and (
        not isinstance(verified_diagnosis, OrderConfigDiagnosis)
        or verified_diagnosis.incident_id != incident_id
        or verified_diagnosis.affected_service != "order-api"
        or run.status != "completed"
        or run.diagnosis is None
        or run.diagnosis.suggested_action is not None
        or verified_diagnosis.evidence_call_ids != run.diagnosis.evidence_call_ids
    ):
        raise ValueError("F04 verified diagnosis does not match the investigation")

    diagnosis_json = (
        json.dumps(asdict(run.diagnosis), ensure_ascii=False, allow_nan=False)
        if run.diagnosis is not None else None
    )
    verified_json = (
        TypeAdapter(OrderConfigDiagnosis).dump_json(verified_diagnosis).decode("utf-8")
        if verified_diagnosis is not None else None
    )
    with closing(connect()) as conn, conn:
        incident = conn.execute(
            "SELECT affected_service FROM incident WHERE incident_id = ?",
            (str(incident_id),),
        ).fetchone()
        if incident is None or incident[0] != "order-api":
            raise ValueError("F04 trace requires an existing order-api incident")
        conn.execute(
            """
            INSERT INTO order_config_agent_run (
                agent_run_id, incident_id, status, diagnosis_json,
                verified_diagnosis_json, tool_calls_json, tool_results_json,
                validated_skill_ids_json, recorded_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(agent_run_id), str(incident_id), run.status,
                diagnosis_json, verified_json,
                json.dumps([c.model_dump(mode="json") for c in run.tool_calls],
                           ensure_ascii=False, allow_nan=False),
                json.dumps([asdict(r) for r in run.tool_results],
                           ensure_ascii=False, allow_nan=False),
                json.dumps(validated_skill_ids),
                datetime.now(timezone.utc).isoformat(),
            ),
        )


def find_order_config_agent_trace(
    incident_id: UUID,
    agent_run_id: UUID,
) -> dict[str, object] | None:
    """Read a saved F04 trace scoped to both the incident and run."""
    with closing(connect()) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT * FROM order_config_agent_run
            WHERE incident_id = ? AND agent_run_id = ?
            """,
            (str(incident_id), str(agent_run_id)),
        ).fetchone()
    if row is None:
        return None

    trace = dict(row)
    for field in (
        "diagnosis", "verified_diagnosis", "tool_calls",
        "tool_results", "validated_skill_ids",
    ):
        payload = trace.pop(f"{field}_json")
        trace[field] = json.loads(payload) if payload is not None else None
    trace["confirmed"] = trace["verified_diagnosis"] is not None
    return trace
