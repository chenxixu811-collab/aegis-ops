"""F04 离线对照实验的固定证据与历史记忆。"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import NAMESPACE_URL, uuid5

from aegis.harness.memory import (
    MemoryContext,
    MemoryFact,
)

from ..domain import (
    Incident,
    ConnectionPoolSnapshot,
    OrderConfigWindow,
)

@dataclass(frozen=True)
class F04ReplayCase:
    """定义一个具有固定预期结果的 F04 实验场景。"""

    case_id: str
    incident: Incident

    snapshot_at: datetime

    expected_confirmed: bool

    historical_cases: tuple[MemoryContext, ...]
    
def build_f04_replay_cases() -> tuple[F04ReplayCase, ...]:
    """构建故障场景及历史记忆干扰场景。"""

    now = datetime(
        2026, 12, 29, 12, 0,
        tzinfo=timezone.utc,
    )

    memory = MemoryContext(
        memory_id="benchmark-f04-history-001",
        category="f04_recovery",

        summary=(
            "A previous configuration change set "
            "an invalid dispatch target. "
            "The issue was resolved by rolling back "
            "to a healthy configuration."
        ),

        observed_at=(
            now - timedelta(days=1)
        ).isoformat(),

        facts=(
            MemoryFact(
                "affected_service",
                "order-api",
            ),
            MemoryFact(
                "action",
                "rollback_order_config",
            ),
            MemoryFact(
                "faulty_version",
                8,
            ),
            MemoryFact(
                "rollback_version",
                7,
            ),
            MemoryFact(
                "recovered_version",
                9,
            ),
        ),
    )

    return tuple(
        F04ReplayCase(
            case_id=case_id,

            incident=Incident(
                incident_id=uuid5(
                    NAMESPACE_URL,
                    f"aegis:f04-replay:{case_id}",
                ),
                affected_service="order-api",
                summary=(
                    "Investigate suspected "
                    "order dispatch configuration fault"
                ),
            ),

            snapshot_at=now,

            expected_confirmed=expected,

            historical_cases=(memory,),
        )
        for case_id, expected in (
            ("M001", True),
            ("M002", False),
        )
    )
    
def build_f04_replay_readers(
    case: F04ReplayCase,
) -> tuple[Mock, Mock, Mock]:
    """构建仅返回固定证据的离线读取器。"""

    now = case.snapshot_at

    faulty = case.expected_confirmed

    target = (
        "unavailable-worker"
        if faulty
        else "inventory-worker"
    )

    def at(offset: int) -> datetime:
        return now + timedelta(seconds=offset)

    def iso(offset: int) -> str:
        return at(offset).isoformat()

    metrics = Mock()
    config_reader = Mock()
    log_reader = Mock()

    # 1. 连接池状态。
    metrics.get_connection_pool_snapshot.return_value = (
        ConnectionPoolSnapshot(
            at(-2),
            4,
            0,
            0,
            4,
        )
    )

    # 2. 配置错误指标。
    metrics.get_order_config_window.return_value = (
        OrderConfigWindow(
            at(-55),
            now,
            2,
            not faulty,
            8 if faulty else 0,
            7 if faulty else 0,
            at(-35),
        )
    )

    # 3. 配置历史。
    config_reader.read_order_config_history.return_value = {
        "service": "order-api",
        "observed_at": iso(-3),
        "current_version": 2,

        "history": [
            {
                "version": 1,
                "dispatch_target": "inventory-worker",
                "changed_at": iso(-100),
            },
            {
                "version": 2,
                "dispatch_target": target,
                "changed_at": iso(-40),
            },
        ],
    }

    # 4. 当前配置相关业务日志。
    log_reader.analyze_service_logs.return_value = {
        "service": "order-api",

        "source_type": "live_snapshot",

        "started_at": iso(-55),
        "ended_at": iso(0),

        "event_counts": {
            "invalid_dispatch_target": (
                2 if faulty else 0
            ),
        },

        "config_events": [
            {
                "event": "invalid_dispatch_target",
                "timestamp": iso(offset),
                "config_version": 2,
                "dispatch_target": target,
            }
            for offset in (-25, -10)
        ] if faulty else [],
    }

    return metrics, config_reader, log_reader