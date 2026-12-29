"""通用 Agent 历史记忆的数据契约与反序列化。"""

import json

from dataclasses import asdict, dataclass
from datetime import datetime
from math import isfinite

from pydantic import TypeAdapter


# 结构化记忆事实支持的基础数据类型。
MemoryValue = str | int | float | bool | None

@dataclass(frozen=True)
class MemoryFact:
    """记录一项独立的结构化记忆事实。"""

    name: str
    value: MemoryValue

    def __post_init__(self) -> None:
        if (
            not isinstance(self.name, str)
            or not self.name.strip()
            or len(self.name) > 100
        ):
            raise ValueError("Invalid memory fact name")

        if type(self.value) not in (
            str,
            int,
            float,
            bool,
            type(None),
        ):
            raise ValueError("Invalid memory fact value")

        if (
            isinstance(self.value, str)
            and len(self.value) > 1000
        ):
            raise ValueError("Memory fact value is too long")

        if (
            type(self.value) is float
            and not isfinite(self.value)
        ):
            raise ValueError("Invalid numeric memory fact")


@dataclass(frozen=True)
class MemoryContext:
    """提供给 Agent 的通用长期记忆上下文。"""

    memory_id: str
    category: str
    summary: str
    observed_at: str

    facts: tuple[MemoryFact, ...] = ()

    def __post_init__(self) -> None:
        # 1. 校验记忆标识、类别及摘要。
        for value, max_length in (
            (self.memory_id, 128),
            (self.category, 64),
            (self.summary, 2000),
        ):
            if (
                not isinstance(value, str)
                or not value.strip()
                or len(value) > max_length
            ):
                raise ValueError(
                    "Invalid memory context text"
                )

        # 2. 记忆时间必须包含时区信息。
        try:
            observed = datetime.fromisoformat(
                self.observed_at
            )

            if observed.utcoffset() is None:
                raise ValueError(
                    "Memory timestamp requires timezone"
                )

        except (TypeError, ValueError) as exc:
            raise ValueError(
                "Invalid memory timestamp"
            ) from exc

        # 3. 校验结构化事实及数量限制。
        if (
            not isinstance(self.facts, tuple)
            or len(self.facts) > 16
            or any(
                not isinstance(fact, MemoryFact)
                for fact in self.facts
            )
        ):
            raise ValueError("Invalid memory facts")

        names = [fact.name for fact in self.facts]

        if len(set(names)) != len(names):
            raise ValueError(
                "Duplicate memory fact names"
            )


@dataclass(frozen=True)
class HistoricalCaseContext:
    """兼容原有 Backlog Agent 的历史案例上下文。"""

    case_id: int
    incident_summary: str
    diagnosis_summary: str
    action: str
    plan_reason: str
    pending_tasks_after: int
    verified_at: str


# Harness 同时接受通用记忆和原有业务案例。
MemoryEntry = HistoricalCaseContext | MemoryContext

# 单次调查允许注入的最大历史记忆数量。
MAX_MEMORY_ENTRIES = 10

# 历史记忆 JSON 的最大 UTF-8 字节数。
MAX_MEMORY_BYTES = 48 * 1024

_memory_context_adapter = TypeAdapter(MemoryContext)


def deserialize_memory_entry(
    payload: object,
) -> MemoryEntry:
    """将持久化 JSON 数据恢复为对应类型的记忆对象。"""

    if not isinstance(payload, dict):
        raise ValueError("Invalid historical memory payload")

    # 通用记忆通过 memory_id 标识。
    if "memory_id" in payload:
        allowed_fields = {
            "memory_id",
            "category",
            "summary",
            "observed_at",
            "facts",
        }

        if not set(payload).issubset(allowed_fields):
            raise ValueError(
                "Unexpected memory context fields"
            )

        return _memory_context_adapter.validate_python(
            payload
        )

    # 兼容历史 Backlog Agent 案例格式。
    return HistoricalCaseContext(**payload)

def validate_memory_snapshot(
    entries: tuple[MemoryEntry, ...],
) -> None:
    """校验一次 Agent 调查使用的历史记忆快照。"""

    # 1. 必须使用不可变序列。
    if not isinstance(entries, tuple):
        raise ValueError(
            "Memory snapshot must be a tuple"
        )

    # 2. 限制历史记忆数量。
    if len(entries) > MAX_MEMORY_ENTRIES:
        raise ValueError(
            "Memory entry limit exceeded"
        )

    seen_ids: set[str] = set()

    # 3. 校验记忆类型及唯一标识。
    for entry in entries:

        if type(entry) is MemoryContext:
            identity = f"memory:{entry.memory_id}"

        elif type(entry) is HistoricalCaseContext:
            if (
                type(entry.case_id) is not int
                or entry.case_id < 1
                or type(entry.pending_tasks_after) is not int
                or entry.pending_tasks_after < 0
                or any(
                    type(value) is not str
                    for value in (
                        entry.incident_summary,
                        entry.diagnosis_summary,
                        entry.action,
                        entry.plan_reason,
                        entry.verified_at,
                    )
                )
            ):
                raise ValueError(
                    "Invalid legacy memory entry"
                )

            identity = f"legacy:{entry.case_id}"

        else:
            raise ValueError(
                "Invalid memory entry type"
            )

        # 4. 拒绝重复记忆。
        if identity in seen_ids:
            raise ValueError(
                "Duplicate memory identity"
            )

        seen_ids.add(identity)

    # 5. 将记忆转换为实际 JSON 数据。
    try:
        payload = json.dumps(
            [asdict(entry) for entry in entries],
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")

    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(
            "Invalid memory serialization"
        ) from exc

    # 6. 限制记忆内容占用的空间。
    if len(payload) > MAX_MEMORY_BYTES:
        raise ValueError(
            "Memory byte budget exceeded"
        )