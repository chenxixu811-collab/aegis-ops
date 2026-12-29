"""Explicit middleware hooks for the agent loop.

Middleware is trusted Python code, not a security sandbox. Request transforms
may only remove optional historical cases; current evidence and tool scope
must remain unchanged. Observers receive metadata, never raw model content.
"""

import logging
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, fields, is_dataclass, replace
from time import perf_counter
from typing import Literal, TypeVar

from pydantic import BaseModel

from .model_client import FinalDiagnosis, ModelClient, ModelRequest, ToolCall, ToolResult
from .tools import ToolRegistry
from .observability import observation_active, record_middleware_event

logger = logging.getLogger(__name__)
T = TypeVar("T")

Phase = Literal["model", "tool"]
Outcome = Literal["started", "succeeded", "failed"]


@dataclass(frozen=True)
class MiddlewareEvent:
    """Metadata-only lifecycle event for one attempted operation."""

    phase: Phase
    outcome: Outcome
    elapsed_seconds: float | None = None
    tool_name: str | None = None
    error_type: str | None = None


class MiddlewareContractError(ValueError):
    """A middleware violated the model-request integrity contract."""


class AgentMiddleware:
    """Override only the hooks required by the extension."""

    def prepare_model_request(self, request: ModelRequest) -> ModelRequest:
        return request

    def on_event(self, event: MiddlewareEvent) -> None:
        pass


def _same_value(left: object, right: object) -> bool:
    """Compare nested values without Python's True == 1 coercion."""
    if type(left) is not type(right):
        return False
    if is_dataclass(left):
        return all(
            _same_value(getattr(left, field.name), getattr(right, field.name))
            for field in fields(left)
        )
    if isinstance(left, BaseModel):
        return _same_value(left.model_dump(), right.model_dump())
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(
            _same_value(value, right[key]) for key, value in left.items()
        )
    if isinstance(left, (tuple, list)):
        return len(left) == len(right) and all(
            _same_value(a, b) for a, b in zip(left, right, strict=True)
        )
    return left == right


class MiddlewareChain:
    """Run preparers in registration order; observers are best-effort."""

    def __init__(self, middlewares: tuple[AgentMiddleware, ...] = ()) -> None:
        self._middlewares = tuple(middlewares)

    def prepare_model_request(self, request: ModelRequest) -> ModelRequest:
        # With no middleware, keep the original execution behavior.
        if not self._middlewares:
            return request

        current = deepcopy(request)
        for middleware in self._middlewares:
            # Isolate nested mutable tool definitions, arguments and results.
            candidate = middleware.prepare_model_request(deepcopy(current))
            self._validate_transform(current, candidate)
            current = deepcopy(candidate)
        return current

    @staticmethod
    def _validate_transform(before: ModelRequest, after: ModelRequest) -> None:
        if type(after) is not ModelRequest:
            raise MiddlewareContractError("Middleware must return ModelRequest")
        if not _same_value(replace(after, historical_cases=before.historical_cases), before):
            raise MiddlewareContractError("Middleware changed protected request data")

        # Optional history can be reduced, never forged, reordered or expanded.
        if not isinstance(after.historical_cases, tuple):
            raise MiddlewareContractError("Middleware history must be a tuple")
        remaining = iter(before.historical_cases)
        for entry in after.historical_cases:
            if not any(_same_value(original, entry) for original in remaining):
                raise MiddlewareContractError("Middleware changed historical evidence")

    def _emit(self, event: MiddlewareEvent) -> None:
        record_middleware_event(event)
        for middleware in self._middlewares:
            try:
                middleware.on_event(event)
            except Exception as exc:
                # Telemetry failure must not corrupt the execution outcome.
                # Do not log exception text, which might contain private data.
                logger.warning(
                    "Middleware observer failed: %s",
                    type(exc).__name__,
                )

    def _invoke(
        self,
        phase: Phase,
        operation: Callable[[], T],
        *,
        tool_name: str | None = None,
        result_error: Callable[[T], str | None] | None = None,
    ) -> T:
        if not self._middlewares and not observation_active():
            return operation()

        self._emit(MiddlewareEvent(phase, "started", tool_name=tool_name))
        started = perf_counter()
        try:
            result = operation()
        except Exception as exc:
            self._emit(MiddlewareEvent(
                phase, "failed", perf_counter() - started,
                tool_name, type(exc).__name__,
            ))
            raise

        error = result_error(result) if result_error is not None else None
        self._emit(MiddlewareEvent(
            phase, "failed" if error is not None else "succeeded",
            perf_counter() - started, tool_name, error,
        ))
        return result

    def decide(
        self, model: ModelClient, request: ModelRequest,
    ) -> ToolCall | FinalDiagnosis:
        return self._invoke("model", lambda: model.decide(request))

    def execute_tool(self, registry: ToolRegistry, call: ToolCall) -> ToolResult:
        # Keep the registry as the sole authority for validation and execution.
        # Never expose a fabricated tool name from untrusted model output.
        if not self._middlewares and not observation_active():
            return registry.execute_model_call(call)
        known_names = (
            {tool.name for tool in registry.model_tools()} if self._middlewares else set()
        )
        return self._invoke(
            "tool", lambda: registry.execute_model_call(call),
            tool_name=call.name if call.name in known_names else None,
            result_error=lambda result: result.error.code if result.error else None,
        )
