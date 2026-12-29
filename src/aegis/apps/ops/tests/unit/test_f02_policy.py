from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from aegis.apps.ops.agent import policy as agent_policy

from aegis.apps.ops.domain import Incident

from aegis.harness.model_client import (
    FinalDiagnosis,
    ToolCall,
    ToolError,
    ToolResult,
)

from aegis.harness.runtime import AgentLoopResult


class F02PolicyTest(TestCase):

    def setUp(self):

        # 固定测试时间，提高测试的可复现性。
        self.now = datetime(
            2026, 12, 27, 16, 0,
            tzinfo=timezone.utc,
        )

        clock = self.enterContext(
            patch.object(
                agent_policy,
                "datetime",
                wraps=datetime,
            )
        )

        clock.now.return_value = self.now

        self.incident = Incident(
            incident_id=uuid4(),
            affected_service="order-api",
            summary="Order API connection pool exhaustion",
        )

        window = {
            "service": "order-api",
            "started_at": (
                self.now - timedelta(seconds=55)
            ).isoformat(),
            "ended_at": self.now.isoformat(),
        }

        # 构造四个正常的工具调用结果。
        self.outputs = (
            {
                "service": "order-api",
                "sampled_at": self.now.isoformat(),
                "capacity": 4,
                "active": 0,
                "reserved": 4,
                "available": 0,
            },
            {
                **window,
                "pool_exhausted_count": 3,
            },
            {
                **window,
                "timeout_count": 3,
                "mean_timeout_wait_seconds": 0.201,
            },
            {
                **window,
                "source_type": "live_snapshot",
                "event_counts": {
                    "connection_pool_exhausted": 3,
                    "pool_wait_timeout": 3,
                },
            },
        )

        self.call_ids = (
            "pool-1",
            "requests-1",
            "wait-1",
            "logs-1",
        )

        tool_names = (
            "read_connection_pool",
            "read_order_requests",
            "read_pool_wait",
            "analyze_service_logs",
        )

        self.run = AgentLoopResult(
            status="completed",
            diagnosis=FinalDiagnosis(
                summary="Connection pool exhausted.",
                evidence_call_ids=self.call_ids,
            ),
            tool_calls=tuple(
                ToolCall(
                    call_id=call_id,
                    name=name,
                    arguments={"service": "order-api"},
                )
                for call_id, name in zip(
                    self.call_ids,
                    tool_names,
                )
            ),
            tool_results=tuple(
                ToolResult(
                    call_id=call_id,
                    output=output,
                )
                for call_id, output in zip(
                    self.call_ids,
                    self.outputs,
                )
            ),
        )

    def modify_output(self, index, **changes):
        """构造修改部分证据后的独立运行结果。"""

        results = list(self.run.tool_results)

        results[index] = replace(
            results[index],
            output={
                **self.outputs[index],
                **changes,
            },
        )

        return replace(
            self.run,
            tool_results=tuple(results),
        )

    def test_accept_valid_evidence(self):

        verified = agent_policy.verify_order_pool_diagnosis(
            self.incident,
            self.run,
        )

        self.assertIsNotNone(verified)
        self.assertEqual(verified.reserved_slots, 4)
        self.assertEqual(verified.pool_exhausted_count, 3)

    def test_reject_invalid_evidence_references(self):

        cases = {
            "fabricated_id": (
                "fake-id",
                *self.call_ids[1:],
            ),
            "missing_log_evidence": self.call_ids[:3],
            "duplicate_reference": (
                *self.call_ids,
                "pool-1",
            ),
        }

        for name, evidence_ids in cases.items():

            with self.subTest(case=name):

                run = replace(
                    self.run,
                    diagnosis=replace(
                        self.run.diagnosis,
                        evidence_call_ids=evidence_ids,
                    ),
                )

                self.assertIsNone(
                    agent_policy.verify_order_pool_diagnosis(
                        self.incident,
                        run,
                    )
                )

    def test_reject_invalid_business_metrics(self):

        cases = {
            "available_connections": self.modify_output(
                0,
                reserved=3,
                available=1,
            ),
            "no_reserved_slots": self.modify_output(
                0,
                active=4,
                reserved=0,
            ),
            "inconsistent_capacity": self.modify_output(
                0,
                reserved=5,
            ),
            "no_pool_exhausted_requests": self.modify_output(
                1,
                pool_exhausted_count=0,
            ),
            "no_connection_timeout": self.modify_output(
                2,
                timeout_count=0,
            ),
            "insufficient_timeout_duration": self.modify_output(
                2,
                mean_timeout_wait_seconds=0.1,
            ),
        }

        for name, run in cases.items():

            with self.subTest(case=name):

                self.assertIsNone(
                    agent_policy.verify_order_pool_diagnosis(
                        self.incident,
                        run,
                    )
                )

    def test_reject_wrong_log_source(self):

        cases = {
            "fixture_logs": self.modify_output(
                3,
                source_type="fixture",
            ),
            "empty_event_counts": self.modify_output(
                3,
                event_counts={},
            ),
        }

        for name, run in cases.items():

            with self.subTest(case=name):

                self.assertIsNone(
                    agent_policy.verify_order_pool_diagnosis(
                        self.incident,
                        run,
                    )
                )

    def test_reject_cross_service_evidence(self):

        run = self.modify_output(
            0,
            service="inventory-worker",
        )

        self.assertIsNone(
            agent_policy.verify_order_pool_diagnosis(
                self.incident,
                run,
            )
        )

        calls = list(self.run.tool_calls)

        calls[0] = calls[0].model_copy(
            update={
                "arguments": {
                    "service": "inventory-worker"
                }
            }
        )

        run = replace(
            self.run,
            tool_calls=tuple(calls),
        )

        self.assertIsNone(
            agent_policy.verify_order_pool_diagnosis(
                self.incident,
                run,
            )
        )

    def test_reject_invalid_evidence_time(self):

        cases = {
            "stale_pool_snapshot": self.modify_output(
                0,
                sampled_at=(
                    self.now - timedelta(seconds=31)
                ).isoformat(),
            ),
            "future_pool_snapshot": self.modify_output(
                0,
                sampled_at=(
                    self.now + timedelta(seconds=1)
                ).isoformat(),
            ),
            "missing_timezone": self.modify_output(
                0,
                sampled_at="2026-12-27T16:00:00",
            ),
            "stale_request_window": self.modify_output(
                1,
                started_at=(
                    self.now - timedelta(seconds=100)
                ).isoformat(),
                ended_at=(
                    self.now - timedelta(seconds=45)
                ).isoformat(),
            ),
            "insufficient_window_overlap": self.modify_output(
                3,
                started_at=(
                    self.now - timedelta(seconds=83)
                ).isoformat(),
                ended_at=(
                    self.now - timedelta(seconds=28)
                ).isoformat(),
            ),
        }

        for name, run in cases.items():

            with self.subTest(case=name):

                self.assertIsNone(
                    agent_policy.verify_order_pool_diagnosis(
                        self.incident,
                        run,
                    )
                )

    def test_reject_failed_tool_evidence(self):

        results = list(self.run.tool_results)

        results[3] = replace(
            results[3],
            output=None,
            error=ToolError(
                "tool_failed",
                "Sandbox unavailable",
            ),
        )

        run = replace(
            self.run,
            tool_results=tuple(results),
        )

        self.assertIsNone(
            agent_policy.verify_order_pool_diagnosis(
                self.incident,
                run,
            )
        )
