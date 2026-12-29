"""业务故障诊断对象。"""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID


@dataclass
class BacklogDiagnosis:
    """诊断结果"""
    incident_id: UUID
    affected_service: str
    pending_tasks: int
    consumption_paused: bool
    recommend_resume: bool


@dataclass(frozen=True)
class WorkerSlowdownDiagnosis:
    pending_tasks: int
    completion_rate_tasks_per_second: float
    mean_duration_seconds: float


@dataclass(frozen=True)
class OrderPoolDiagnosis:
    """通过确定性证据校验的订单连接池故障诊断。"""

    incident_id: UUID
    affected_service: str

    capacity: int
    reserved_slots: int

    pool_exhausted_count: int
    timeout_count: int
    mean_timeout_wait_seconds: float

    log_exhausted_count: int

    evidence_call_ids: tuple[str, ...]
    verified_at: datetime


@dataclass(frozen=True)
class OrderConfigDiagnosis:
    """Verified F04 fault; not permission to modify a configuration."""

    incident_id: UUID
    affected_service: str
    faulty_version: int
    faulty_changed_at: datetime
    rollback_version: int
    rollback_changed_at: datetime
    current_version_error_count: int
    log_error_count: int
    evidence_call_ids: tuple[str, ...]
    verified_at: datetime
