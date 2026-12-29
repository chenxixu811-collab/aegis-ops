from dataclasses import dataclass
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from .memory import (
    HistoricalCaseContext,
    MemoryEntry,
)

class ModelUnavailableError(Exception):
    """模型服务暂时不可用。"""
    
class ModelTimeoutError(ModelUnavailableError):
    """模型服务请求超时。"""

class ModelInsufficientBalanceError(ModelUnavailableError):
    """The upstream model account has insufficient balance."""


@dataclass(frozen=True)
class ToolDefinition:
    name: str
    description: str
    parameters: dict[str, JsonValue]
    
class ToolCall(BaseModel):
   """模型发出的一次工具请求""" 
   model_config = ConfigDict(extra="forbid", strict=True)
   
   call_id:str = Field(min_length=1)
   name:str = Field(min_length=1)
   arguments: dict[str, JsonValue]
   
ToolErrorCode = Literal[
    "tool_not_available",
    "invalid_arguments",
    "out_of_scope",
    "tool_failed",
]

@dataclass(frozen=True)
class ToolError:
    code: ToolErrorCode
    message: str
    
@dataclass(frozen=True)
class ToolResult:
    call_id: str
    output: JsonValue = None
    error: ToolError | None = None
    
@dataclass(frozen=True)
class FinalDiagnosis:
    summary: str
    evidence_call_ids: tuple[str, ...] = ()
    suggested_action: str | None = None
    
    
@dataclass(frozen=True)
class ModelRequest:
    incident_summary: str
    affected_service: str
    tools: tuple[ToolDefinition, ...]
    
    
    tool_results: tuple[ToolResult, ...] = ()
    tool_calls:tuple[ToolCall, ...] = ()
    # 同时支持通用记忆和原有历史案例。
    historical_cases: tuple[MemoryEntry, ...] = ()

class ModelClient(Protocol):
    def decide(self, request: ModelRequest) -> ToolCall | FinalDiagnosis:
        """选择一个工具，或返回最终诊断。"""
        ...
