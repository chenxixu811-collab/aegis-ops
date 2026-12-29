"""Verify evidence provenance, ID isolation and the real F04 policy."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from aegis.apps.ops.agent import policy
from aegis.apps.ops.agent.multi_agent.roles import F04_SUB_AGENTS
from aegis.apps.ops.agent.multi_agent.verification import verify_f04_multi_agent
from aegis.apps.ops.domain import Incident
from aegis.harness.model_client import FinalDiagnosis, ToolCall, ToolError, ToolResult
from aegis.harness.multi_agent.contracts import CoordinatorRun, SubAgentOutcome, SubAgentRun, SubAgentTask
from aegis.harness.multi_agent.evidence import (
    audit_sub_agent_evidence,
    merge_sub_agent_evidence,
)
from aegis.harness.runtime import AgentLoopResult


class MultiAgentEvidenceTest(TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 28, 13, 0, tzinfo=timezone.utc)
        clock = self.enterContext(patch.object(policy, "datetime", wraps=datetime))
        clock.now.return_value = self.now
        self.incident = Incident(uuid4(), "order-api", "F04 configuration failure")
        parent_id = uuid4()
        window = dict(service="order-api", started_at=self.at(-55), ended_at=self.at(0))
        outputs = {
            "read_order_config_history": dict(service="order-api", observed_at=self.at(-3), current_version=2, history=[
                dict(version=1, dispatch_target="inventory-worker", changed_at=self.at(-100)),
                dict(version=2, dispatch_target="unavailable-worker", changed_at=self.at(-40)),
            ]),
            "read_order_config_metrics": dict(window, version=2, dispatch_config_valid=False,
                config_error_count=8, current_version_error_count=7, current_version_first_sample_at=self.at(-35)),
            "read_connection_pool": dict(service="order-api", sampled_at=self.at(-2), capacity=4, active=0, reserved=0, available=4),
            "analyze_service_logs": dict(window, source_type="live_snapshot", event_counts={"invalid_dispatch_target": 2}, config_events=[
                dict(event="invalid_dispatch_target", timestamp=self.at(-25), config_version=2, dispatch_target="unavailable-worker"),
                dict(event="invalid_dispatch_target", timestamp=self.at(-10), config_version=2, dispatch_target="unavailable-worker"),
            ]),
        }
        outcomes = []
        for spec in F04_SUB_AGENTS:
            task = SubAgentTask(uuid4(), parent_id, self.incident.incident_id, self.incident.summary, "order-api")
            ids = ("call_01", "call_02")
            result = AgentLoopResult("completed", FinalDiagnosis("observed", ids),
                tuple(ToolResult(i, output=outputs[n]) for i, n in zip(ids, spec.allowed_tools)),
                tuple(ToolCall(call_id=i, name=n, arguments={"service": "order-api"}) for i, n in zip(ids, spec.allowed_tools)))
            run = SubAgentRun(uuid4(), task, spec, self.now, self.now, result)
            outcomes.append(SubAgentOutcome(task, spec, run))
        self.coordinator = CoordinatorRun(parent_id, self.incident.incident_id, self.now, self.now, tuple(outcomes))

    def at(self, seconds):
        return (self.now + timedelta(seconds=seconds)).isoformat()

    def edit_outcome(self, index=0, **changes):
        outcomes = list(self.coordinator.outcomes)
        outcomes[index] = replace(outcomes[index], **changes)
        return replace(self.coordinator, outcomes=tuple(outcomes))

    def edit_result(self, index=0, **changes):
        run = self.coordinator.outcomes[index].run
        return self.edit_outcome(index, run=replace(run, result=replace(run.result, **changes)))

    def merge(self, coordinator=None):
        return merge_sub_agent_evidence(coordinator or self.coordinator, F04_SUB_AGENTS, "order-api")

    def test_cross_agent_id_namespace_and_real_policy(self):
        verification = verify_f04_multi_agent(self.incident, self.coordinator)
        self.assertTrue(verification.confirmed)
        merged = verification.merged_run
        ids = tuple(call.call_id for call in merged.tool_calls)
        self.assertEqual(len(set(ids)), 4)
        self.assertEqual(ids, tuple(r.call_id for r in merged.tool_results))
        self.assertEqual(ids, merged.diagnosis.evidence_call_ids)
        self.assertEqual(ids, verification.verified_diagnosis.evidence_call_ids)
        self.assertEqual(verification.verified_diagnosis.rollback_version, 1)
        for outcome in self.coordinator.outcomes:
            for original in outcome.run.result.tool_calls:
                self.assertIn(f"{outcome.run.agent_run_id}:{original.call_id}", ids)
            self.assertEqual(outcome.run.result.diagnosis.evidence_call_ids, ("call_01", "call_02"))

    def test_partial_and_failed_rejected(self):
        partial = self.edit_outcome(run=None, error="RuntimeError")
        self.assertIsNone(self.merge(partial))
        failed = replace(partial, outcomes=tuple(replace(o, run=None, error="RuntimeError") for o in partial.outcomes))
        self.assertIsNone(self.merge(failed))

    def test_missing_fabricated_and_duplicate_citations(self):
        for ids in ((), ("call_01",), ("call_01", "fake"), ("call_01", "call_01")):
            with self.subTest(ids=ids):
                self.assertIsNone(self.merge(self.edit_result(diagnosis=FinalDiagnosis("claim", ids))))

    def test_tool_call_result_integrity(self):
        result = self.coordinator.outcomes[0].run.result
        for changes in (dict(tool_calls=result.tool_calls[:1]), dict(tool_results=result.tool_results[:1]),
                        dict(tool_calls=(result.tool_calls[0],) * 2), dict(tool_results=(result.tool_results[0],) * 2)):
            with self.subTest(changes=changes):
                self.assertIsNone(self.merge(self.edit_result(**changes)))

    def test_failed_tool_and_recovery_action_rejected(self):
        result = self.coordinator.outcomes[0].run.result
        failed = replace(result.tool_results[0], error=ToolError("tool_failed", "failed"))
        self.assertIsNone(self.merge(self.edit_result(tool_results=(failed, result.tool_results[1]))))
        self.assertIsNone(self.merge(self.edit_result(diagnosis=replace(result.diagnosis, suggested_action="rollback"))))

    def test_wrong_service_or_tool_rejected(self):
        result = self.coordinator.outcomes[0].run.result
        for change in ({"name": "analyze_service_logs"}, {"arguments": {"service": "inventory-worker"}}):
            call = result.tool_calls[0].model_copy(update=change)
            self.assertIsNone(self.merge(self.edit_result(tool_calls=(call, result.tool_calls[1]))))

    def test_wrong_parent_and_incident_rejected(self):
        outcome = self.coordinator.outcomes[0]
        for field in ("parent_run_id", "incident_id"):
            task = replace(outcome.task, **{field: uuid4()})
            self.assertIsNone(self.merge(self.edit_outcome(task=task, run=replace(outcome.run, task=task))))
        self.assertFalse(verify_f04_multi_agent(Incident(uuid4(), "order-api", "other"), self.coordinator).confirmed)

    def test_duplicate_task_or_run_id_rejected(self):
        a, b = self.coordinator.outcomes
        self.assertIsNone(self.merge(self.edit_outcome(1, run=replace(b.run, agent_run_id=a.run.agent_run_id))))
        task = replace(b.task, task_id=a.task.task_id)
        self.assertIsNone(self.merge(self.edit_outcome(1, task=task, run=replace(b.run, task=task))))

    def test_role_mismatch_rejected(self):
        self.assertIsNone(self.merge(replace(self.coordinator, outcomes=self.coordinator.outcomes[::-1])))
        self.assertIsNone(self.merge(replace(self.coordinator, outcomes=self.coordinator.outcomes[:1])))

    def test_stale_or_contradictory_evidence_not_confirmed(self):
        result = self.coordinator.outcomes[0].run.result
        for changes in ({"dispatch_config_valid": True}, {"ended_at": self.at(-31)}):
            evidence = replace(result.tool_results[0], output={**result.tool_results[0].output, **changes})
            coordinator = self.edit_result(tool_results=(evidence, result.tool_results[1]))
            verification = verify_f04_multi_agent(self.incident, coordinator)
            self.assertIsNotNone(verification.merged_run)
            self.assertFalse(verification.confirmed)

    def assert_rejected_report(self, coordinator, code, role="metrics_agent", call_id=None, tool_name=None):
        report = audit_sub_agent_evidence(coordinator, F04_SUB_AGENTS, "order-api")
        self.assertFalse(report.accepted)
        self.assertIsNone(report.merged_run)
        self.assertIsNotNone(report.issue)
        self.assertEqual(report.issue.code, code)
        self.assertEqual(report.issue.role, role)
        self.assertEqual(report.issue.call_id, call_id)
        self.assertEqual(report.issue.tool_name, tool_name)
        self.assertIsNone(self.merge(coordinator))

    def test_audit_success_matches_legacy_merge(self):
        report = audit_sub_agent_evidence(self.coordinator, F04_SUB_AGENTS, "order-api")
        self.assertTrue(report.accepted)
        self.assertIsNone(report.issue)
        self.assertEqual(report.merged_run, self.merge())
        self.assertEqual(len(report.merged_run.tool_results), 4)

    def test_audit_child_lifecycle_and_missing_diagnosis(self):
        cases = (
            (self.edit_outcome(run=None, error="RuntimeError"), "sub_agent_failed"),
            (self.edit_result(status="budget_exhausted", diagnosis=None), "sub_agent_incomplete"),
            (self.edit_result(diagnosis=None), "missing_diagnosis"),
            (self.edit_result(diagnosis=FinalDiagnosis("unsafe", suggested_action="rollback")), "unauthorized_action"),
        )
        for coordinator, code in cases:
            with self.subTest(code=code):
                self.assert_rejected_report(coordinator, code)

    def test_audit_role_scope_and_duplicate_identity(self):
        self.assert_rejected_report(replace(self.coordinator, outcomes=self.coordinator.outcomes[::-1]), "role_mismatch", role=None)
        a, b = self.coordinator.outcomes
        task = replace(a.task, parent_run_id=uuid4())
        self.assert_rejected_report(self.edit_outcome(task=task, run=replace(a.run, task=task)), "scope_mismatch")
        self.assert_rejected_report(self.edit_outcome(1, run=replace(b.run, agent_run_id=a.run.agent_run_id)), "duplicate_identity", role="change_agent")

    def test_audit_citation_and_duplicate_call_id(self):
        for ids, code in (
            (("call_01", "fabricated"), "citation_mismatch"),
            (("call_01", "call_01"), "duplicate_call_id"),
        ):
            with self.subTest(code=code):
                self.assert_rejected_report(self.edit_result(diagnosis=FinalDiagnosis("claim", ids)), code)

    def test_audit_tool_permissions_and_missing_required_tools(self):
        run = self.coordinator.outcomes[0].run.result
        unauthorized = run.tool_calls[0].model_copy(update={"name": "analyze_service_logs"})
        self.assert_rejected_report(self.edit_result(tool_calls=(unauthorized, run.tool_calls[1])), "tool_permissions_mismatch")
        self.assert_rejected_report(self.edit_result(
            tool_calls=run.tool_calls[:1], tool_results=run.tool_results[:1],
            diagnosis=FinalDiagnosis("partial", ("call_01",)),
        ), "missing_required_tools")

    def test_audit_duplicate_tool(self):
        run = self.coordinator.outcomes[0].run.result
        repeated_call = run.tool_calls[0].model_copy(update={"call_id": "call_03"})
        repeated_result = replace(run.tool_results[0], call_id="call_03")
        self.assert_rejected_report(self.edit_result(
            tool_calls=run.tool_calls + (repeated_call,),
            tool_results=run.tool_results + (repeated_result,),
            diagnosis=FinalDiagnosis("duplicate", ("call_01", "call_02", "call_03")),
        ), "duplicate_tool")

    def test_audit_failed_tool_and_cross_service_include_provenance(self):
        run = self.coordinator.outcomes[1].run.result
        call = run.tool_calls[1]
        failed = replace(run.tool_results[1], error=ToolError("tool_failed", "failed"))
        self.assert_rejected_report(self.edit_result(1, tool_results=(run.tool_results[0], failed)),
            "tool_failed", role="change_agent", call_id=call.call_id, tool_name=call.name)
        wrong_service = call.model_copy(update={"arguments": {"service": "inventory-worker"}})
        self.assert_rejected_report(self.edit_result(1, tool_calls=(run.tool_calls[0], wrong_service)),
            "cross_service", role="change_agent", call_id=call.call_id, tool_name=call.name)

    def test_two_stage_verification_reports_are_distinct(self):
        verified = verify_f04_multi_agent(self.incident, self.coordinator)
        self.assertTrue(verified.confirmed)
        self.assertIsNone(verified.merge_issue)
        self.assertTrue(verified.policy_report.confirmed)
        self.assertEqual(verified.policy_report.verified_diagnosis, verified.verified_diagnosis)
        failure = verify_f04_multi_agent(self.incident, self.edit_outcome(run=None, error="RuntimeError"))
        self.assertFalse(failure.confirmed)
        self.assertEqual(failure.merge_issue.code, "sub_agent_failed")
        self.assertIsNone(failure.policy_report)
        self.assertIsNone(failure.merged_run)

    def test_policy_conflict_report_has_namespaced_provenance(self):
        result = self.coordinator.outcomes[0].run.result
        metrics = replace(result.tool_results[0], output={**result.tool_results[0].output, "version": 3})
        changed = self.edit_result(tool_results=(metrics, result.tool_results[1]))
        verified = verify_f04_multi_agent(self.incident, changed)
        self.assertFalse(verified.confirmed)
        self.assertIsNone(verified.merge_issue)
        self.assertIsNotNone(verified.merged_run)
        self.assertEqual(verified.policy_report.reason, "version_conflict")
        expected = {call.call_id for call in verified.merged_run.tool_calls
                    if call.name in ("read_order_config_history", "read_order_config_metrics")}
        self.assertEqual(set(verified.policy_report.evidence_call_ids), expected)
        self.assertEqual(len(expected), 2)

    def test_audit_distinguishes_parent_deadline_skipped_child(self):
        coordinator = self.edit_outcome(1, run=None, error="CoordinatorDeadlineExceeded")
        self.assert_rejected_report(coordinator, "coordinator_deadline_exceeded", role="change_agent")

    def coordinator_with_memory(self, first, second):
        outcomes = []
        for outcome, entries in zip(self.coordinator.outcomes, (first, second), strict=True):
            task = replace(outcome.task, historical_cases=entries)
            outcomes.append(replace(outcome, task=task, run=replace(outcome.run, task=task)))
        return replace(self.coordinator, outcomes=tuple(outcomes))

    def test_audit_accepts_consistent_memory_without_adding_evidence(self):
        from aegis.harness.memory import MemoryContext

        memory = MemoryContext("f04-recovery:1", "f04", "Verified rollback", self.at(-1000))
        coordinator = self.coordinator_with_memory((memory,), (memory,))
        result = verify_f04_multi_agent(self.incident, coordinator)
        self.assertTrue(result.confirmed)
        self.assertEqual(len(result.merged_run.tool_results), 4)
        self.assertEqual(result.merged_run, self.merge(self.coordinator))
        self.assertNotIn(memory.memory_id, result.verified_diagnosis.evidence_call_ids)

    def test_audit_rejects_different_agent_memory_snapshots(self):
        from aegis.harness.memory import MemoryContext

        memory = MemoryContext("f04-recovery:1", "f04", "Verified rollback", self.at(-1000))
        for other in ((), (replace(memory, summary="Changed"),)):
            with self.subTest(other=other):
                coordinator = self.coordinator_with_memory((memory,), other)
                self.assert_rejected_report(coordinator, "memory_snapshot_mismatch", role="change_agent")
                self.assertFalse(verify_f04_multi_agent(self.incident, coordinator).confirmed)

    def test_audit_rejects_invalid_memory_for_either_agent(self):
        from aegis.harness.memory import MemoryContext

        memory = MemoryContext("f04-recovery:1", "f04", "Verified rollback", self.at(-1000))
        repeated = (memory, memory)
        self.assert_rejected_report(self.coordinator_with_memory(repeated, (memory,)),
                                    "invalid_memory_snapshot", role=None)
        self.assert_rejected_report(self.coordinator_with_memory((memory,), repeated),
                                    "invalid_memory_snapshot", role="change_agent")

    def test_audit_rejects_memory_id_collision_with_real_tool_call(self):
        from aegis.harness.memory import MemoryContext

        memory = MemoryContext("call_01", "f04", "Previous case", self.at(-1000))
        coordinator = self.coordinator_with_memory((memory,), (memory,))
        self.assert_rejected_report(coordinator, "memory_evidence_collision")
        self.assertFalse(verify_f04_multi_agent(self.incident, coordinator).confirmed)
