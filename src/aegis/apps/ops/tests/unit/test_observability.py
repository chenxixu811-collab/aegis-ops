"""Runtime telemetry and provider usage acceptance; no external model calls."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from threading import Barrier
from unittest import TestCase
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from aegis.apps.ops import api
from aegis.harness.context import ContextBudget, ContextBudgetMiddleware, ContextEngine
from aegis.harness.deepseek_client import DeepSeekModelClient
from aegis.harness.model_client import FinalDiagnosis, ModelRequest, ToolCall
from aegis.harness.observability import (
    REGISTRY, loop_scope, observation_active, observe_provider_call,
    recent_loop_reports,
)
from aegis.harness.runtime import run_agent_loop
from aegis.harness.tools import ToolRegistry


def request():
    return ModelRequest("Secret incident text", "order-api", ())


class ObservabilityTest(TestCase):
    def test_lifecycle_counts_and_no_raw_content(self):
        model = Mock()
        model.decide.side_effect = [
            ToolCall(call_id="not-a-label", name="private-model-output", arguments={}),
            FinalDiagnosis("private diagnosis"),
        ]
        with loop_scope(incident_id="test-incident", role="test-role"):
            result = run_agent_loop(model, ToolRegistry(), request())
        report = recent_loop_reports(1)[0]
        self.assertEqual(result.status, "completed")
        self.assertEqual(report["model_attempts"], 2)
        self.assertEqual(report["model_succeeded"], 2)
        self.assertEqual(report["tool_attempts"], 1)
        self.assertEqual(report["tool_failed"], 1)
        self.assertEqual(report["incident_id"], "test-incident")
        self.assertIsNone(report["total_tokens"])
        self.assertGreaterEqual(report["elapsed_seconds"], 0)
        self.assertNotIn("private-model-output", repr(report))
        self.assertNotIn("Secret incident text", repr(report))
        self.assertNotIn("private diagnosis", repr(report))
        self.assertFalse(observation_active())

    def test_failed_runtime_is_recorded_and_exception_propagates(self):
        model = Mock()
        model.decide.side_effect = RuntimeError("secret failure")
        with self.assertRaises(RuntimeError):
            run_agent_loop(model, ToolRegistry(), request())
        report = recent_loop_reports(1)[0]
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["model_failed"], 1)
        self.assertNotIn("secret failure", repr(report))
        self.assertFalse(observation_active())

    def test_context_rejection_not_counted_as_provider_request(self):
        model = Mock()
        result = run_agent_loop(
            model, ToolRegistry(), request(),
            middlewares=(ContextBudgetMiddleware(ContextEngine(
                ContextBudget(max_estimated_tokens=3, reserved_output_tokens=1,
                              framing_overhead_tokens=1),
            )),),
        )
        self.assertEqual(result.status, "budget_exhausted")
        report = recent_loop_reports(1)[0]
        self.assertEqual(report["context_budget_rejections"], 1)
        self.assertEqual(report["provider_requests"], 0)
        self.assertEqual(report["model_attempts"], 0)
        model.decide.assert_not_called()

    def test_known_and_missing_usage_are_separated(self):
        class Model:
            def decide(self, request):
                observe_provider_call(lambda: SimpleNamespace(
                    usage=SimpleNamespace(prompt_tokens=8, completion_tokens=2, total_tokens=10),
                ))
                observe_provider_call(lambda: SimpleNamespace(usage=None))
                return FinalDiagnosis("done")
        key = {"kind": "total"}
        before = REGISTRY.get_sample_value("aegis_agent_tokens_total", key) or 0
        run_agent_loop(Model(), ToolRegistry(), request())
        report = recent_loop_reports(1)[0]
        self.assertEqual(report["provider_requests"], 2)
        self.assertEqual(report["provider_responses"], 2)
        self.assertEqual(report["usage_reported_responses"], 1)
        self.assertEqual(report["usage_missing_responses"], 1)
        self.assertEqual(report["total_tokens"], 10)
        self.assertEqual(REGISTRY.get_sample_value("aegis_agent_tokens_total", key), before + 10)

    def test_provider_failure_and_invalid_usage_do_not_invent_tokens(self):
        class Model:
            def decide(self, request):
                observe_provider_call(lambda: SimpleNamespace(
                    usage=SimpleNamespace(prompt_tokens=True, completion_tokens=2, total_tokens=3),
                ))
                def fail():
                    raise RuntimeError("provider secret")
                observe_provider_call(fail)
        with self.assertRaises(RuntimeError):
            run_agent_loop(Model(), ToolRegistry(), request())
        report = recent_loop_reports(1)[0]
        self.assertEqual(report["provider_requests"], 2)
        self.assertEqual(report["provider_failures"], 1)
        self.assertEqual(report["usage_missing_responses"], 1)
        self.assertIsNone(report["total_tokens"])

    def test_parallel_threads_have_independent_usage_and_scope(self):
        barrier = Barrier(2, timeout=5)
        def worker(role, count):
            class Model:
                def decide(self, request):
                    barrier.wait()
                    observe_provider_call(lambda: SimpleNamespace(usage=SimpleNamespace(
                        prompt_tokens=count, completion_tokens=1, total_tokens=count+1,
                    )))
                    return FinalDiagnosis("done")
            with loop_scope(coordinator_run_id="test-parallel", role=role):
                run_agent_loop(Model(), ToolRegistry(), request())
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(worker, "a", 20)
            b = pool.submit(worker, "b", 40)
            a.result()
            b.result()
        reports = {r["role"]: r for r in recent_loop_reports(2)}
        self.assertEqual(reports["a"]["total_tokens"], 21)
        self.assertEqual(reports["b"]["total_tokens"], 41)
        self.assertNotEqual(reports["a"]["loop_id"], reports["b"]["loop_id"])
        self.assertEqual(reports["a"]["coordinator_run_id"], "test-parallel")

    def test_actual_sdk_response_usage_even_when_diagnosis_invalid(self):
        env = {"DEEPSEEK_API_KEY": "test", "DEEPSEEK_BASE_URL": "http://example.invalid",
               "DEEPSEEK_MODEL": "test", "DEEPSEEK_TIMEOUT_SECONDS": "5", "DEEPSEEK_MAX_RETRIES": "0"}
        with patch.dict("os.environ", env), patch("aegis.harness.deepseek_client.OpenAI") as sdk:
            client = sdk.return_value.__enter__.return_value
            client.chat.completions.create.return_value = SimpleNamespace(
                usage=SimpleNamespace(prompt_tokens=30, completion_tokens=5, total_tokens=35),
                choices=[SimpleNamespace(message=SimpleNamespace(content="invalid JSON", tool_calls=None))],
            )
            with self.assertRaises(ValueError):
                run_agent_loop(DeepSeekModelClient(system_prompt="Return JSON."),
                               ToolRegistry(), request())
        report = recent_loop_reports(1)[0]
        self.assertEqual(report["provider_responses"], 1)
        self.assertEqual(report["model_failed"], 1)
        self.assertEqual(report["total_tokens"], 35)

    def test_read_only_http_observations_do_not_call_model(self):
        model = Mock()
        model.decide.return_value = FinalDiagnosis("done")
        run_agent_loop(model, ToolRegistry(), request())
        client = TestClient(api.app)
        metrics = client.get("/metrics")
        self.assertEqual(metrics.status_code, 200)
        self.assertIn("aegis_agent_loops_total", metrics.text)
        response = client.get("/observability/runs?limit=1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        self.assertEqual(client.get("/observability/runs?limit=101").status_code, 422)
        model.decide.assert_called_once()

    def test_recent_limit_validation(self):
        for limit in (0, 101, True):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                recent_loop_reports(limit)
