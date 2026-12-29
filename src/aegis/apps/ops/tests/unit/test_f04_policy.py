from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from aegis.apps.ops.agent import policy
from aegis.apps.ops.domain import Incident
from aegis.harness.model_client import FinalDiagnosis, ToolCall, ToolResult
from aegis.harness.runtime import AgentLoopResult


class F04PolicyTest(TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 28, 13, 0, tzinfo=timezone.utc)
        clock = self.enterContext(patch.object(policy, "datetime", wraps=datetime))
        clock.now.return_value = self.now
        self.incident = Incident(uuid4(), "order-api", "Suspected configuration fault")
        window = dict(service="order-api", started_at=self._at(-55), ended_at=self._at(0))
        self.outputs = [
            {
                "service": "order-api", "observed_at": self._at(-3), "current_version": 2,
                "history": [
                    {"version": 1, "dispatch_target": "inventory-worker", "changed_at": self._at(-100)},
                    {"version": 2, "dispatch_target": "unavailable-worker", "changed_at": self._at(-40)},
                ],
            },
            dict(window, version=2, dispatch_config_valid=False,
                 config_error_count=8, current_version_error_count=7,
                 current_version_first_sample_at=self._at(-35)),
            dict(service="order-api", sampled_at=self._at(-2), capacity=4, active=0, reserved=0, available=4),
            dict(window, source_type="live_snapshot", event_counts={"invalid_dispatch_target": 2},
                 config_events=[
                     dict(event="invalid_dispatch_target", timestamp=self._at(-25),
                          config_version=2, dispatch_target="unavailable-worker"),
                     dict(event="invalid_dispatch_target", timestamp=self._at(-10),
                          config_version=2, dispatch_target="unavailable-worker"),
                 ]),
        ]
        names = ("read_order_config_history", "read_order_config_metrics",
                 "read_connection_pool", "analyze_service_logs")
        self.ids = tuple(f"f04-{i}" for i in range(4))
        self.run = AgentLoopResult(
            status="completed",
            diagnosis=FinalDiagnosis(summary="Config fault", evidence_call_ids=self.ids),
            tool_calls=tuple(ToolCall(call_id=i, name=n, arguments={"service": "order-api"})
                             for i, n in zip(self.ids, names)),
            tool_results=tuple(ToolResult(call_id=i, output=o) for i, o in zip(self.ids, self.outputs)),
        )

    def _at(self, seconds):
        return (self.now + timedelta(seconds=seconds)).isoformat()

    def _edit(self, index, **changes):
        results = list(self.run.tool_results)
        results[index] = replace(results[index], output={**self.outputs[index], **changes})
        return replace(self.run, tool_results=tuple(results))

    def _verify(self, run=None):
        return policy.verify_order_config_diagnosis(self.incident, self.run if run is None else run)

    def test_valid_configuration_fault(self):
        result = self._verify()
        self.assertIsNotNone(result)
        self.assertEqual(result.faulty_version, 2)
        self.assertEqual(result.rollback_version, 1)
        self.assertEqual(result.current_version_error_count, 7)
        self.assertEqual(result.log_error_count, 2)

    def test_missing_or_stale_history(self):
        self.assertIsNone(self._verify(self._edit(0, history=[])))
        self.assertIsNone(self._verify(self._edit(0, observed_at=self._at(-31))))

    def test_mismatch_or_no_business_impact(self):
        for changes in ({"version": 3}, {"current_version_error_count": 0},
                        {"dispatch_config_valid": True}, {"current_version_error_count": 1}):
            with self.subTest(changes=changes):
                self.assertIsNone(self._verify(self._edit(1, **changes)))

    def test_concurrent_pool_fault_rejected(self):
        self.assertIsNone(self._verify(self._edit(2, reserved=4, available=0)))
        self.assertIsNone(self._verify(self._edit(
            3, event_counts={"invalid_dispatch_target": 2, "pool_wait_timeout": 1},
        )))

    def test_other_version_or_nonoverlapping_logs_rejected(self):
        for changes in (
            {"config_version": 1},
            {"timestamp": self._at(-39)},
        ):
            entries = [dict(entry, **changes) for entry in self.outputs[3]["config_events"]]
            self.assertIsNone(self._verify(self._edit(3, config_events=entries)))
        self.assertIsNone(self._verify(self._edit(3, source_type="fixture")))
        self.assertIsNone(self._verify(self._edit(3, config_events=[])))

    def test_citation_and_action_guards(self):
        for ids in (self.ids[:-1], self.ids[:-1] + ("fabricated",)):
            diagnosis = FinalDiagnosis(summary="Fault", evidence_call_ids=ids)
            self.assertIsNone(self._verify(replace(self.run, diagnosis=diagnosis)))
        self.assertIsNone(self._verify(replace(
            self.run, diagnosis=FinalDiagnosis(
                summary="Fault", evidence_call_ids=self.ids, suggested_action="restore_config",
            ),
        )))

    def assert_policy_rejected(self, run, reason, ids):
        report = policy.audit_order_config_diagnosis(self.incident, run)
        self.assertFalse(report.confirmed)
        self.assertIsNone(report.verified_diagnosis)
        self.assertEqual(report.reason, reason)
        self.assertEqual(report.evidence_call_ids, ids)
        self.assertIsNone(self._verify(run))

    def test_report_confirmed_preserves_original_diagnosis(self):
        report = policy.audit_order_config_diagnosis(self.incident, self.run)
        self.assertTrue(report.confirmed)
        self.assertIsNone(report.reason)
        self.assertEqual(report.verified_diagnosis, self._verify())
        self.assertEqual(report.evidence_call_ids, self.ids)

    def test_report_version_and_configuration_conflicts(self):
        for changes, reason in (
            ({"version": 3}, "version_conflict"),
            ({"dispatch_config_valid": True}, "configuration_conflict"),
        ):
            with self.subTest(reason=reason):
                self.assert_policy_rejected(self._edit(1, **changes), reason, self.ids[:2])
        future_version = [dict(entry, config_version=3) for entry in self.outputs[3]["config_events"]]
        self.assert_policy_rejected(self._edit(3, config_events=future_version),
                                    "version_conflict", (self.ids[0], self.ids[3]))

    def test_report_stale_and_invalid_times(self):
        cases = (
            (0, {"observed_at": self._at(-31)}),
            (1, {"ended_at": self._at(-31), "started_at": self._at(-86)}),
            (2, {"sampled_at": self._at(-31)}),
            (3, {"ended_at": self._at(-31), "started_at": self._at(-86)}),
        )
        for index, changes in cases:
            with self.subTest(index=index):
                self.assert_policy_rejected(self._edit(index, **changes), "stale_evidence", (self.ids[index],))
        self.assert_policy_rejected(self._edit(0, observed_at=self._at(1)), "invalid_time_evidence", (self.ids[0],))
        self.assert_policy_rejected(self._edit(1, current_version_first_sample_at=self._at(-41)),
                                    "invalid_time_evidence", self.ids[:2])

    def test_report_overlap_threshold_is_inclusive(self):
        entries = [dict(entry, timestamp=self._at(offset)) for entry, offset in zip(self.outputs[3]["config_events"], (-30, -26))]
        at_threshold = self._edit(3, started_at=self._at(-80), ended_at=self._at(-25), config_events=entries)
        self.assertTrue(policy.audit_order_config_diagnosis(self.incident, at_threshold).confirmed)
        below_threshold = self._edit(3, started_at=self._at(-81), ended_at=self._at(-26), config_events=entries)
        self.assert_policy_rejected(below_threshold, "window_overlap_insufficient", (self.ids[1], self.ids[3]))

    def test_report_healthy_and_unsafe_rollback_history(self):
        history = self.outputs[0]["history"]
        healthy = [history[0], dict(history[1], dispatch_target="inventory-worker")]
        self.assert_policy_rejected(self._edit(0, history=healthy), "configuration_not_faulty", (self.ids[0],))
        no_rollback = [dict(history[0], dispatch_target="unavailable-worker"), history[1]]
        self.assert_policy_rejected(self._edit(0, history=no_rollback), "no_healthy_rollback", (self.ids[0],))
        self.assert_policy_rejected(self._edit(0, history=[]), "invalid_history", (self.ids[0],))

    def test_report_pool_conflict_vs_malformed_snapshot(self):
        self.assert_policy_rejected(self._edit(2, reserved=4, available=0), "concurrent_pool_fault", (self.ids[2],))
        self.assert_policy_rejected(self._edit(2, active=-1), "invalid_pool_snapshot", (self.ids[2],))
        self.assert_policy_rejected(self._edit(3, event_counts={"invalid_dispatch_target": 2, "pool_wait_timeout": 1}),
                                    "concurrent_pool_fault", (self.ids[2], self.ids[3]))

    def test_report_insufficient_vs_conflicting_evidence(self):
        self.assert_policy_rejected(self._edit(1, current_version_error_count=0), "insufficient_business_errors", (self.ids[1],))
        self.assert_policy_rejected(self._edit(1, current_version_error_count=1), "log_metric_conflict", (self.ids[1], self.ids[3]))
        self.assert_policy_rejected(self._edit(3, source_type="fixture"), "invalid_log_evidence", (self.ids[3],))
        older = [dict(entry, config_version=1) for entry in self.outputs[3]["config_events"]]
        self.assert_policy_rejected(self._edit(3, config_events=older), "insufficient_log_evidence", (self.ids[3],))
        no_evidence = replace(self.run, diagnosis=FinalDiagnosis("missing", self.ids[:-1]))
        self.assert_policy_rejected(no_evidence, "insufficient_evidence", ())
        unauthorized = replace(self.run, diagnosis=FinalDiagnosis("unsafe", self.ids, "rollback"))
        self.assert_policy_rejected(unauthorized, "invalid_investigation", ())
