"""Stable public repository API; implementations live in persistence/."""

from pathlib import Path

from .persistence.database import (
    init_db,
)

from .persistence.incidents import (
    save_incident,
    find_incident,
    save_incident_evidence,
    list_incident_evidence,
)

from .persistence.recovery_plans import (
    save_recovery_plan,
    save_order_recovery_plan,
    find_order_recovery_source,
    find_order_config_recovery_source,
    claim_order_recovery,
    approve_pending_plan,
    claim_worker_resume,
    claim_worker_recovery,
    finish_worker_recovery,
    finish_worker_resume,
    find_recovery_plan,
    list_incident_recovery_plans,
    list_incident_plan_events,
    list_executing_recovery_plans,
    save_order_config_recovery_plan,
    claim_order_config_recovery,
    save_order_config_multi_agent_recovery_plan,
    find_order_config_multi_agent_recovery_source,
)

from .persistence.agent_runs import (
    AgentCheckpointConflictError,
    save_backlog_agent_run,
    save_backlog_agent_checkpoint,
    find_backlog_agent_checkpoint,
    find_backlog_agent_checkpoint_with_backend,
    find_backlog_agent_trace,
    save_order_agent_run,
    find_order_agent_trace,
    save_order_config_agent_run,
    find_order_config_agent_trace,
)

from .persistence.runs import (
    save_run,
    find_backlog_workflow_progress,
    find_run,
    find_recovery_run,
)

from .persistence.recovery_cases import (
    remember_recovery_case,
    find_recovery_case,
    list_related_recovery_cases,
    remember_order_config_recovery_case,
    find_order_config_recovery_case,
    list_related_order_config_recovery_cases,
)

from .persistence.verification import (
    save_recovery_verification,
    save_order_recovery_verification,
    list_order_recovery_verifications,
    save_processing_verification_baseline,
    find_processing_verification_baseline,
    list_recovery_verifications,
    save_order_config_recovery_verification,
    list_order_config_recovery_verifications,
)

from .persistence.multi_agent_runs import (
    save_f04_multi_agent_run,
    find_f04_multi_agent_trace,
)

from .persistence.investigations import (
    begin_routed_investigation,
    finish_routed_investigation,
    find_routed_investigation,
)


# Keep the original configuration entry point for callers and test isolation.
DB_PATH = Path("data") / "aegis_ops.sqlite3"


__all__ = [
    "DB_PATH",
    "init_db",
    "save_incident",
    "find_incident",
    "save_incident_evidence",
    "list_incident_evidence",
    "save_recovery_plan",
    "save_order_recovery_plan",
    "find_order_recovery_source",
    "claim_order_recovery",
    "approve_pending_plan",
    "claim_worker_resume",
    "claim_worker_recovery",
    "finish_worker_recovery",
    "finish_worker_resume",
    "find_recovery_plan",
    "list_incident_recovery_plans",
    "list_incident_plan_events",
    "list_executing_recovery_plans",
    "AgentCheckpointConflictError",
    "save_backlog_agent_run",
    "save_backlog_agent_checkpoint",
    "find_backlog_agent_checkpoint",
    "find_backlog_agent_checkpoint_with_backend",
    "find_backlog_agent_trace",
    "save_run",
    "find_backlog_workflow_progress",
    "find_run",
    "find_recovery_run",
    "remember_recovery_case",
    "find_recovery_case",
    "list_related_recovery_cases",
    "save_recovery_verification",
    "save_order_recovery_verification",
    "list_order_recovery_verifications",
    "save_processing_verification_baseline",
    "find_processing_verification_baseline",
    "list_recovery_verifications",
    "save_order_agent_run",
    "find_order_agent_trace",
    "save_order_config_agent_run",
    "find_order_config_agent_trace",
    "save_order_config_recovery_plan",
    "find_order_config_recovery_source",
    "claim_order_config_recovery",
    "save_order_config_recovery_verification",
    "list_order_config_recovery_verifications",
    "save_f04_multi_agent_run",
    "find_f04_multi_agent_trace",
    "save_order_config_multi_agent_recovery_plan",
    "find_order_config_multi_agent_recovery_source",
    "remember_order_config_recovery_case",
    "find_order_config_recovery_case",
    "list_related_order_config_recovery_cases",
    "begin_routed_investigation",
    "finish_routed_investigation",
    "find_routed_investigation",
]
