from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from uuid import UUID

class RunStatus(str,Enum):
    """一次运行得生命周期状态"""
    
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    
@dataclass(frozen=True)
class Run:
    """记录一次操作的执行情况"""
    
    run_id: UUID
    operation: str
    started_at: datetime
    status: RunStatus = RunStatus.RUNNING
    finished_at: datetime | None = None
    error: str | None = None