import json
import os
from dataclasses import asdict
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    OpenAI,
)

from openai.types.chat import ChatCompletionMessageParam
from pydantic import BaseModel, ConfigDict, Field

from .context import (
    ContextBudget,
    ContextBudgetMiddleware,
    ContextEngine,
    estimate_json_tokens,
)
from .middleware import MiddlewareChain
from .observability import observe_provider_call
from .model_client import (
    FinalDiagnosis,
    ModelInsufficientBalanceError,
    ModelRequest,
    ModelUnavailableError,
    ToolCall,
    ModelTimeoutError,
)


class DiagnosisOutput(BaseModel):
    """校验模型提交的最终诊断。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    summary: str = Field(min_length=1)
    evidence_call_ids: list[str]
    suggested_action: str | None

class DeepSeekModelClient:
    def __init__(
        self,
        *,
        system_prompt: str,
        allowed_actions: tuple[str, ...] = (),
        context_budget: ContextBudget | None = None,
    ) -> None:
        if not system_prompt.strip():
            raise ValueError("System prompt must not be empty")
        self.system_prompt = system_prompt
        self.allowed_actions = frozenset(allowed_actions)
        self.context_budget = context_budget
        
    def _build_context(self, request: ModelRequest):
        messages: list[ChatCompletionMessageParam] = [
            {
                "role": "system",
                "content": self.system_prompt,
            },
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "affected_service": request.affected_service,
                        "incident_summary": request.incident_summary,
                        "historical_cases": [
                            asdict(case)
                            for case in request.historical_cases
                        ],
                    },
                    ensure_ascii=False,
                ),
            },
        ]

        for call, result in zip(
            request.tool_calls, request.tool_results, strict=True
        ):
            if call.call_id != result.call_id:
                raise ValueError("Tool call ID does not match its result")

            messages.append({
                "role": "assistant",
                "tool_calls": [{
                    "id": call.call_id,
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(call.arguments),
                    },
                }],
            })
            messages.append({
                "role": "tool",
                "tool_call_id": result.call_id,
                "content": json.dumps(asdict(result), ensure_ascii=False),
            })

        attempted_names = {call.name for call in request.tool_calls}
        tools = [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters,
                },
            }
            for tool in request.tools if tool.name not in attempted_names
        ]
        return messages, tools

    def estimate_input_tokens(self, request: ModelRequest) -> int:
        """Estimate serialized provider input, including system prompt and schemas."""
        messages, tools = self._build_context(request)
        return estimate_json_tokens({
            "messages": messages,
            "tools": tools or None,
            "tool_choice": "auto" if tools else "none",
            "response_format": {"type": "json_object"},
            "thinking": {"type": "disabled"},
        })

    def decide(self, request: ModelRequest) -> ToolCall | FinalDiagnosis:
        api_key = os.environ.get("DEEPSEEK_API_KEY")
        if not api_key:
            raise RuntimeError("Please set DEEPSEEK_API_KEY in .env")

        if self.context_budget is not None:
            engine = ContextEngine(
                self.context_budget, estimator=self.estimate_input_tokens,
            )
            request = MiddlewareChain(
                (ContextBudgetMiddleware(engine),)
            ).prepare_model_request(request)
        messages, tools = self._build_context(request)

        with OpenAI(
            api_key=api_key,
            base_url=os.environ["DEEPSEEK_BASE_URL"],
            timeout=float(os.environ["DEEPSEEK_TIMEOUT_SECONDS"]),
            max_retries=int(os.environ["DEEPSEEK_MAX_RETRIES"]),
        ) as client:
            try:
                response = observe_provider_call(lambda: client.chat.completions.create(
                                model=os.environ["DEEPSEEK_MODEL"],
                                messages=messages,
                                tools=tools or None,
                                tool_choice="auto" if tools else "none",
                                response_format={"type": "json_object"},
                                max_tokens=(
                                    self.context_budget.reserved_output_tokens
                                    if self.context_budget is not None else 512
                                ),
                                extra_body={"thinking": {"type": "disabled"}},
                            ))
            except APITimeoutError as exc:
                raise ModelTimeoutError(
                    "DeepSeek request timed out"
                ) from exc
            except APIConnectionError as exc:
                raise ModelUnavailableError("DeepSeek is unavailable") from exc
            except APIStatusError as exc:
                if exc.status_code == 402:
                    raise ModelInsufficientBalanceError(
                        "DeepSeek account has insufficient balance"
                    ) from exc
                raise

        message = response.choices[0].message
        calls = message.tool_calls or []

        if calls:
            # 调试时只打印工具类型和名称，方便确认模型这一轮提了几个请求。
            print(
                "Model tool requests:",
                [
                    (item.type, getattr(getattr(item, "function", None), "name", None))
                    for item in calls
                ],
            )

            offered_names = {item["function"]["name"] for item in tools}
            for call in calls:
                if call.type == "function" and call.function.name in offered_names:
                    return ToolCall(
                        call_id=call.id,
                        name=call.function.name,
                        arguments=json.loads(call.function.arguments),
                    )

            raise ValueError("Model returned no available function call")

        output = DiagnosisOutput.model_validate_json(message.content or "")
        if (
            output.suggested_action is not None
            and output.suggested_action not in self.allowed_actions
        ):
            raise ValueError(
                "Diagnosis proposes a disallowed recovery action"
            )
        successful_ids = {
            item.call_id for item in request.tool_results
            if item.error is None
        }
        if not set(output.evidence_call_ids).issubset(successful_ids):
            raise ValueError("Diagnosis cites an unavailable tool result")

        return FinalDiagnosis(
            summary=output.summary,
            evidence_call_ids=tuple(output.evidence_call_ids),
            suggested_action=output.suggested_action,
        )
