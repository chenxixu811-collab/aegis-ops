"""Bounded model context: keep current evidence, trim optional memory.

The default counter uses UTF-8 JSON bytes as a conservative heuristic.
It is not a tokenizer or a guarantee of provider context-window capacity.
"""

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace

from .middleware import AgentMiddleware
from .model_client import ModelRequest
from .observability import record_context_projection


class ContextBudgetExceeded(ValueError):
    """Mandatory context does not fit the configured estimate budget."""


@dataclass(frozen=True)
class ContextBudget:
    max_estimated_tokens: int = 65_536
    reserved_output_tokens: int = 512
    framing_overhead_tokens: int = 512

    def __post_init__(self) -> None:
        values = (
            self.max_estimated_tokens,
            self.reserved_output_tokens,
            self.framing_overhead_tokens,
        )
        if (
            any(type(value) is not int or value < 0 for value in values)
            or self.reserved_output_tokens < 1
            or self.max_estimated_tokens <= (
                self.reserved_output_tokens + self.framing_overhead_tokens
            )
        ):
            raise ValueError("Invalid context budget")

    @property
    def available_input_tokens(self) -> int:
        return (
            self.max_estimated_tokens
            - self.reserved_output_tokens
            - self.framing_overhead_tokens
        )


def estimate_json_tokens(payload: object) -> int:
    """Approximate input size as UTF-8 bytes of a compact JSON representation."""
    return len(json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8"))


def estimate_model_request(request: ModelRequest) -> int:
    """Provider-neutral estimate (excludes a provider's external system prompt)."""
    raw = asdict(request)
    raw["tool_calls"] = [call.model_dump(mode="json") for call in request.tool_calls]
    return estimate_json_tokens(raw)


@dataclass(frozen=True)
class ContextProjection:
    request: ModelRequest
    original_estimated_input_tokens: int
    estimated_input_tokens: int
    dropped_memory_count: int


class ContextEngine:
    """Preserve the ordered prefix of memory supplied by the caller.

    The application supplies memories ordered by priority (recent first for
    F04). The engine never rewrites evidence, tool schemas or memory facts.
    """

    def __init__(
        self,
        budget: ContextBudget,
        estimator: Callable[[ModelRequest], int] = estimate_model_request,
    ) -> None:
        self.budget = budget
        self.estimator = estimator

    def _estimate(self, request: ModelRequest) -> int:
        count = self.estimator(request)
        if type(count) is not int or count < 0:
            raise ValueError("Invalid estimated input token count")
        return count

    def project(self, request: ModelRequest) -> ContextProjection:
        limit = self.budget.available_input_tokens
        original = self._estimate(request)
        if original <= limit:
            return ContextProjection(request, original, original, 0)

        required = replace(request, historical_cases=())
        required_size = self._estimate(required)
        if required_size > limit:
            raise ContextBudgetExceeded("Mandatory context exceeds estimate budget")

        # Select the longest fitting prefix, maintaining caller priority.
        for count in range(len(request.historical_cases) - 1, 0, -1):
            candidate = replace(
                request, historical_cases=request.historical_cases[:count],
            )
            size = self._estimate(candidate)
            if size <= limit:
                return ContextProjection(
                    candidate, original, size, len(request.historical_cases) - count,
                )
        return ContextProjection(
            required, original, required_size, len(request.historical_cases),
        )


class ContextBudgetMiddleware(AgentMiddleware):
    def __init__(self, engine: ContextEngine) -> None:
        self.engine = engine

    def prepare_model_request(self, request: ModelRequest) -> ModelRequest:
        try:
            projection = self.engine.project(request)
        except ContextBudgetExceeded:
            record_context_projection(rejected=True)
            raise
        record_context_projection(projection.dropped_memory_count)
        return projection.request
