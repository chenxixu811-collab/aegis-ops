from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from copy import deepcopy
from pydantic import BaseModel, JsonValue, ValidationError

from .model_client import ToolCall, ToolDefinition, ToolError, ToolResult


@dataclass(frozen=True)
class _ReadOnlyTool:
    definition: ToolDefinition
    parameters: type[BaseModel]
    scope: dict[str, JsonValue]


class ToolRegistry:
    """保存工具名称和对应的 Python 函数。"""

    def __init__(self) -> None:
        self._tools: dict[str, Callable[..., Any]] = {}
        self._model_tools: dict[str, _ReadOnlyTool] = {}

    def register(self, name: str, handler: Callable[..., Any]) -> None:
        """把工具名绑定到一个函数。"""
        if name in self._tools:
            raise ValueError(f"Tool already registered: {name}")

        self._tools[name] = handler

    def register_read_only(
        self,
        name: str,
        handler: Callable[..., JsonValue],
        *,
        description: str,
        parameters: type[BaseModel],
        scoped_arguments: Mapping[str, JsonValue],
    ) -> None:
        definition = ToolDefinition(name, description, parameters.model_json_schema())
        self.register(name, handler)
        self._model_tools[name] = _ReadOnlyTool(
            definition, parameters, dict(scoped_arguments)
        )

    def model_tools(self) -> tuple[ToolDefinition, ...]:
        return tuple(tool.definition for tool in self._model_tools.values())

    def subset_read_only(
        self,
        allowed_tools: tuple[str, ...],
    ) -> "ToolRegistry":
        """根据允许名单创建独立的只读工具注册表。"""

        # 1. 校验工具权限名单是否合法。
        if (
            not allowed_tools
            or len(set(allowed_tools)) != len(allowed_tools)
        ):
            raise ValueError(
                "Invalid tool allowlist"
            )

        # 2. 所有工具必须是父注册表中的只读模型工具。
        for name in allowed_tools:
            if name not in self._model_tools:
                raise ValueError(
                    f"Read-only tool unavailable: {name}"
                )

        # 3. 创建独立注册表。
        subset = ToolRegistry()

        # 4. 仅注册被明确授权的工具。
        for name in allowed_tools:
            tool = self._model_tools[name]

            subset.register_read_only(
                name=name,
                handler=self._tools[name],
                description=tool.definition.description,
                parameters=tool.parameters,
                scoped_arguments=deepcopy(tool.scope),
            )

        return subset
    
    def execute_model_call(self, call: ToolCall) -> ToolResult:
        tool = self._model_tools.get(call.name)
        if tool is None:
            return ToolResult(
                call.call_id,
                error=ToolError("tool_not_available", "Tool is unavailable to the model"),
            )

        try:
            arguments = tool.parameters.model_validate(call.arguments).model_dump()
        except ValidationError as exc:
            details = ", ".join(
                f"{'.'.join(map(str, issue['loc']))}: {issue['type']}"
                for issue in exc.errors(include_input=False, include_context=False)
            )
            return ToolResult(
                call.call_id, error=ToolError("invalid_arguments", details)
            )

        if any(arguments[key] != value for key, value in tool.scope.items() if key in arguments) or not tool.scope.keys() <= arguments.keys():
            return ToolResult(
                call.call_id,
                error=ToolError("out_of_scope", "Arguments exceed the incident scope"),
            )

        try:
            output = self.invoke(call.name, **arguments)
        except Exception:
            return ToolResult(
                call.call_id, error=ToolError("tool_failed", "Tool execution failed")
            )
        return ToolResult(call.call_id, output=output)

    def invoke(self, name: str, **kwargs: Any) -> Any:
        """按名称找到工具，并将参数传给它。"""
        if name not in self._tools:
            raise LookupError(f"Tool not registered: {name}")

        handler = self._tools[name]
        return handler(**kwargs)
