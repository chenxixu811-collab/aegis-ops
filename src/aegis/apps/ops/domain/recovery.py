"""恢复计划、状态事件、验证记录与历史案例。"""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID
from typing import Literal

from .metrics import ConnectionPoolSnapshot, OrderRequestWindow, ConnectionPoolWaitWindow, OrderConfigWindow


ORDER_POOL_RECOVERY_ACTION = "release_order_pool_reservations"

# F04：将订单服务配置恢复到已验证的正确版本。
ORDER_CONFIG_RECOVERY_ACTION = "rollback_order_config"


@dataclass(frozen=True)
class RecoveryPlan:
    """记录针对某次事故提出的回复动作和理由"""
    
    plan_id: UUID
    incident_id: UUID
    affected_service: str
    action: str
    reason: str
    status: str = "pending_approval"


@dataclass(frozen=True)
class RecoveryPlanEvent:
    """记录一张恢复计划在什么时间发生了什么。"""

    plan_id: UUID
    event_type: str
    occurred_at: datetime


@dataclass(frozen=True)
class RecoveryVerification:
    """记录一次恢复验证时观察到的指标和判断。"""

    plan_id: UUID
    affected_service: str
    pending_tasks: int
    consumption_paused: bool
    outcome: str
    checked_at: datetime


@dataclass(frozen=True)
class RecoveryCase:
    """记录一次经过验证的历史故障恢复案例。"""

    verification_id: int  # 定位此次恢复验证
    incident_id: UUID  # 定位原始事故
    agent_run_id: UUID  # 定位 Agent 诊断及工具证据
    plan_id: UUID  # 定位恢复计划
    execution_run_id: UUID  # 定位恢复动作执行记录

    affected_service: str
    incident_summary: str
    diagnosis_summary: str
    action: str
    plan_reason: str
    pending_tasks_after: int
    verified_at: datetime


@dataclass(frozen=True)
class OrderConfigRecoveryCase:
    """记录已经通过独立验证的 F04 历史恢复经验。"""

    # 历史案例及事故身份。
    verification_id: int
    incident_id: UUID
    plan_id: UUID
    execution_run_id: UUID

    # 原始调查来源。
    source_kind: Literal[
        "single_agent",
        "multi_agent",
    ]
    source_run_id: UUID

    # 事故及恢复动作描述。
    affected_service: str
    incident_summary: str
    diagnosis_summary: str
    action: str
    plan_reason: str

    # 原始故障及回滚版本。
    faulty_version: int
    rollback_version: int
    recovered_version: int

    # 原始故障证据统计。
    current_version_error_count: int
    log_error_count: int

    # 恢复后的业务观察。
    dispatch_success_count: int
    verified_at: datetime
    

@dataclass(frozen=True)
class OrderRecoveryVerification:
    """Independent post-execution observations of Order API health."""

    plan_id: UUID
    affected_service: str
    outcome: Literal["waiting_for_samples", "not_recovered", "recovered"]
    checked_at: datetime
    pool: ConnectionPoolSnapshot
    requests: OrderRequestWindow
    wait: ConnectionPoolWaitWindow


@dataclass(frozen=True)
class OrderConfigRecoveryVerification:
    """记录 F04 配置回滚后的独立验证结果。"""

    plan_id: UUID
    execution_run_id: UUID
    affected_service: str

    outcome: Literal[
        "waiting_for_samples",
        "not_recovered",
        "recovered",
    ]

    checked_at: datetime

    expected_version: int
    observed_version: int
    history_matches: bool

    config: OrderConfigWindow
    pool: ConnectionPoolSnapshot

    log_started_at: datetime
    log_ended_at: datetime

    dispatch_success_count: int
    request_failure_count: int