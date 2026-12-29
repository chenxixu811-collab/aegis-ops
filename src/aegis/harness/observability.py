"""Metadata-only, process-local Runtime observability.

Each loop owns its collector via ContextVar, including loops on separate
coordinator worker threads. Metrics do not participate in diagnosis/policy.
"""

from collections import deque
from collections.abc import Callable
from contextvars import ContextVar
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from functools import wraps
from threading import Lock
from time import perf_counter
from typing import TYPE_CHECKING, ParamSpec, TypeVar
from uuid import uuid4

from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest

if TYPE_CHECKING:
    from .middleware import MiddlewareEvent

P = ParamSpec("P")
T = TypeVar("T")
REGISTRY = CollectorRegistry()
LOOPS = Counter("aegis_agent_loops", "Ended runtime loop segments", ("status",), registry=REGISTRY)
LOOP_DURATION = Histogram("aegis_agent_loop_duration_seconds", "Runtime loop wall time", registry=REGISTRY)
OPERATIONS = Counter("aegis_agent_operations", "Runtime lifecycle operations", ("phase", "outcome"), registry=REGISTRY)
OP_DURATION = Histogram("aegis_agent_operation_duration_seconds", "Runtime operation elapsed time", ("phase",), registry=REGISTRY)
PROVIDER_REQUESTS = Counter("aegis_agent_provider_requests", "SDK invocation outcomes (not transport retries)", ("outcome",), registry=REGISTRY)
USAGE_RESPONSES = Counter("aegis_agent_usage_responses", "SDK responses with or without reported usage", ("coverage",), registry=REGISTRY)
TOKENS = Counter("aegis_agent_tokens", "Provider-reported token counts only", ("kind",), registry=REGISTRY)
CONTEXT_PROJECTIONS = Counter("aegis_agent_context_projections", "Local context projection outcomes", ("outcome",), registry=REGISTRY)
RECENT_LIMIT = 100


@dataclass
class LoopTelemetry:
    loop_id: str
    incident_id: str | None = None
    agent_run_id: str | None = None
    coordinator_run_id: str | None = None
    role: str | None = None
    status: str = "running"
    elapsed_seconds: float = 0
    model_attempts: int = 0
    model_succeeded: int = 0
    model_failed: int = 0
    model_seconds: float = 0
    tool_attempts: int = 0
    tool_succeeded: int = 0
    tool_failed: int = 0
    tool_seconds: float = 0
    provider_requests: int = 0
    provider_responses: int = 0
    provider_failures: int = 0
    usage_reported_responses: int = 0
    usage_missing_responses: int = 0
    # None means no reported usage, not zero consumption.
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    context_projections: int = 0
    context_budget_rejections: int = 0
    dropped_memory_entries: int = 0


@dataclass(frozen=True)
class LoopScope:
    incident_id: str | None = None
    agent_run_id: str | None = None
    coordinator_run_id: str | None = None
    role: str | None = None


_scope: ContextVar[LoopScope] = ContextVar("aegis_loop_scope", default=LoopScope())


@contextmanager
def loop_scope(**metadata):
    """Bind business IDs to a loop, never as Prometheus labels."""
    token = _scope.set(replace(_scope.get(), **metadata))
    try:
        yield
    finally:
        _scope.reset(token)


_active: ContextVar[LoopTelemetry | None] = ContextVar("aegis_active_loop", default=None)
_recent: deque[LoopTelemetry] = deque(maxlen=RECENT_LIMIT)
_lock = Lock()


def observation_active() -> bool:
    return _active.get() is not None


def recent_loop_reports(limit: int = 20) -> list[dict]:
    if type(limit) is not int or not 1 <= limit <= RECENT_LIMIT:
        raise ValueError("Invalid recent loop limit")
    with _lock:
        return [asdict(item) for item in list(reversed(_recent))[:limit]]


def prometheus_payload() -> bytes:
    return generate_latest(REGISTRY)


def observe_agent_loop(operation: Callable[P, T]) -> Callable[P, T]:
    """Keep the original API, including propagated exceptions."""

    @wraps(operation)
    def observed(*args: P.args, **kwargs: P.kwargs) -> T:
        report = LoopTelemetry(loop_id=str(uuid4()), **asdict(_scope.get()))
        token = _active.set(report)
        start = perf_counter()
        status = "failed"
        try:
            result = operation(*args, **kwargs)
            candidate = getattr(result, "status", None)
            if candidate in ("completed", "budget_exhausted", "duplicate_call_id", "timed_out"):
                status = candidate
            return result
        finally:
            _active.reset(token)
            report.status = status
            report.elapsed_seconds = perf_counter() - start
            with _lock:
                _recent.append(report)
            LOOPS.labels(status).inc()
            LOOP_DURATION.observe(report.elapsed_seconds)
    return observed


def record_middleware_event(event: "MiddlewareEvent") -> None:
    report = _active.get()
    if report is None:
        return
    phase, outcome = event.phase, event.outcome
    if phase not in ("model", "tool") or outcome not in ("started", "succeeded", "failed"):
        return
    OPERATIONS.labels(phase, outcome).inc()
    if outcome == "started":
        key = f"{phase}_attempts"
        setattr(report, key, getattr(report, key) + 1)
        return
    key = f"{phase}_{outcome}"
    setattr(report, key, getattr(report, key) + 1)
    if event.elapsed_seconds is not None:
        key = f"{phase}_seconds"
        setattr(report, key, getattr(report, key) + event.elapsed_seconds)
        OP_DURATION.labels(phase).observe(event.elapsed_seconds)


def record_context_projection(dropped: int = 0, *, rejected: bool = False) -> None:
    report = _active.get()
    if report is None:
        return
    if rejected:
        report.context_budget_rejections += 1
        CONTEXT_PROJECTIONS.labels("rejected").inc()
    else:
        report.context_projections += 1
        report.dropped_memory_entries += dropped
        CONTEXT_PROJECTIONS.labels("trimmed" if dropped else "unchanged").inc()


def observe_provider_call(operation: Callable[[], T]) -> T:
    """Count one SDK call and accept only valid provider-reported usage."""
    report = _active.get()
    if report is None:
        return operation()
    report.provider_requests += 1
    try:
        result = operation()
    except Exception:
        report.provider_failures += 1
        PROVIDER_REQUESTS.labels("failed").inc()
        raise
    report.provider_responses += 1
    PROVIDER_REQUESTS.labels("returned").inc()
    usage = getattr(result, "usage", None)
    counts = tuple(getattr(usage, field, None) for field in (
        "prompt_tokens", "completion_tokens", "total_tokens",
    ))
    if any(type(count) is not int or not 0 <= count <= 2**53 - 1 for count in counts):
        report.usage_missing_responses += 1
        USAGE_RESPONSES.labels("missing").inc()
        return result
    report.usage_reported_responses += 1
    USAGE_RESPONSES.labels("reported").inc()
    for field, kind, count in zip(
        ("prompt_tokens", "completion_tokens", "total_tokens"),
        ("prompt", "completion", "total"), counts, strict=True,
    ):
        setattr(report, field, (getattr(report, field) or 0) + count)
        TOKENS.labels(kind).inc(count)
    return result
