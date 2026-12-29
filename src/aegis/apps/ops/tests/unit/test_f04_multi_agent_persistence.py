"""F04 Multi-Agent application and SQLite trace acceptance checks."""

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import URLError
from uuid import UUID, uuid4

from aegis.apps.ops import repository
from aegis.apps.ops.agent import policy
from aegis.apps.ops.agent.multi_agent.coordinator import run_f04_multi_agent
from aegis.apps.ops.agent.multi_agent.roles import F04_SUB_AGENTS
from aegis.apps.ops.agent.multi_agent.verification import verify_f04_multi_agent
from aegis.apps.ops.application.errors import (
    AgentSkillConfigurationError, IncidentNotFoundError, RecoveryNotNeededError,
    RecoveryPlanNotPendingError, RecoveryPlanNotExecutableError,
    RecoveryExecutionUnknownError,
)
from aegis.apps.ops.application import recovery_service
from aegis.apps.ops.application.multi_agent_service import investigate_f04_multi_agent
from aegis.apps.ops.domain import ConnectionPoolSnapshot, Incident, OrderConfigWindow
from aegis.apps.ops.domain.recovery import ORDER_CONFIG_RECOVERY_ACTION
from aegis.harness.model_client import FinalDiagnosis, ToolCall
from aegis.harness.multi_agent.evidence import EvidenceIssue


class F04MultiAgentPersistenceTest(TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(repository, "DB_PATH", directory / "ops.sqlite3"))
        repository.init_db()
        self.incident = Incident(uuid4(), "order-api", "Suspected configuration fault")
        repository.save_incident(self.incident)
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        clock = self.enterContext(patch.object(policy, "datetime", wraps=datetime))
        clock.now.return_value = self.now
        self.metrics, self.config, self.logs = Mock(), Mock(), Mock()
        self.window = OrderConfigWindow(
            self.at(-55), self.now, 2, False, 8, 7, self.at(-35),
        )
        self.metrics.get_order_config_window.return_value = self.window
        self.metrics.get_connection_pool_snapshot.return_value = ConnectionPoolSnapshot(self.at(-2), 4, 0, 0, 4)
        self.config.read_order_config_history.return_value = {
            "service": "order-api", "current_version": 2, "observed_at": self.iso(-3),
            "history": [
                {"version": 1, "dispatch_target": "inventory-worker", "changed_at": self.iso(-100)},
                {"version": 2, "dispatch_target": "unavailable-worker", "changed_at": self.iso(-40)},
            ],
        }
        self.logs.analyze_service_logs.return_value = {
            "service": "order-api", "source_type": "live_snapshot", "started_at": self.iso(-55),
            "ended_at": self.iso(0), "event_counts": {"invalid_dispatch_target": 2},
            "config_events": [
                {"event": "invalid_dispatch_target", "timestamp": self.iso(offset),
                 "config_version": 2, "dispatch_target": "unavailable-worker"}
                for offset in (-25, -10)
            ],
        }
        self.models = {}
        for spec in F04_SUB_AGENTS:
            model = Mock()
            model.decide.side_effect = [
                ToolCall(call_id=f"call_{i}", name=name, arguments={"service": "order-api"})
                for i, name in enumerate(spec.allowed_tools)
            ] + [FinalDiagnosis("observations", ("call_0", "call_1"))]
            self.models[spec.role] = model
        self.factory = Mock(side_effect=self.models.__getitem__)

    def at(self, offset):
        return self.now + timedelta(seconds=offset)

    def iso(self, offset):
        return self.at(offset).isoformat()

    def investigate(self, incident_id=None):
        return investigate_f04_multi_agent(
            incident_id or self.incident.incident_id, self.metrics, self.config, self.logs,
            model_factory=self.factory,
        )

    def replay(self, trace):
        return repository.find_f04_multi_agent_trace(self.incident.incident_id, UUID(trace["coordinator_run_id"]))

    def coordinator(self):
        return run_f04_multi_agent(self.incident, self.metrics, self.config, self.logs, model_factory=self.factory)

    def test_parallel_trace_persisted_and_recovery_eligible(self):
        from aegis.apps.ops.schemas import F04MultiAgentTraceResponse

        with patch.dict("os.environ", {"AEGIS_F04_EXECUTION_MODE": "parallel"}):
            trace = self.investigate()
        self.assertTrue(trace["confirmed"])
        self.assertEqual(trace["coordinator"]["execution_mode"], "parallel")
        self.assertEqual(trace["coordinator"]["worker_count"], 2)
        self.assertEqual(self.replay(trace), trace)
        serialized = F04MultiAgentTraceResponse.model_validate(trace)
        self.assertEqual(serialized.coordinator.execution_mode, "parallel")
        plan = recovery_service.propose_order_config_multi_agent_recovery(
            self.incident.incident_id, UUID(trace["coordinator_run_id"]),
        )
        self.assertEqual(plan.status, "pending_approval")

    def test_confirmed_trace_persisted_and_replayed(self):
        trace = self.investigate()
        self.assertEqual(trace["status"], "completed")
        self.assertTrue(trace["confirmed"])
        self.assertEqual(trace["validated_skill_ids"], ["f04"])
        self.assertEqual(trace["verified_diagnosis"]["rollback_version"], 1)
        self.assertEqual(len(trace["merged_run"]["tool_results"]), 4)
        self.assertIsNone(trace["merge_issue"])
        report = trace["policy_report"]
        self.assertIsNone(report["reason"])
        self.assertEqual(report["verified_diagnosis"], trace["verified_diagnosis"])
        self.assertEqual(report["evidence_call_ids"], trace["verified_diagnosis"]["evidence_call_ids"])
        outcomes = trace["coordinator"]["outcomes"]
        self.assertEqual(len(outcomes), 2)
        for outcome in outcomes:
            self.assertTrue(outcome["completed"])
            self.assertEqual(outcome["task"]["parent_run_id"], trace["coordinator_run_id"])
            self.assertEqual(len(outcome["run"]["result"]["tool_results"]), 2)
        repository.init_db()
        self.assertEqual(self.replay(trace), trace)
        self.assertEqual(self.factory.call_count, 2)

    def test_unconfirmed_trace_persisted(self):
        self.metrics.get_order_config_window.return_value = replace(self.window, dispatch_config_valid=True)
        trace = self.investigate()
        self.assertEqual(trace["status"], "completed")
        self.assertFalse(trace["confirmed"])
        self.assertIsNotNone(trace["merged_run"])
        self.assertIsNone(trace["verified_diagnosis"])
        self.assertIsNone(trace["merge_issue"])
        report = trace["policy_report"]
        self.assertEqual(report["reason"], "configuration_conflict")
        self.assertIsNone(report["verified_diagnosis"])
        self.assertEqual(len(report["evidence_call_ids"]), 2)
        self.assertEqual(self.replay(trace), trace)

    def test_partial_trace_persisted(self):
        self.models[F04_SUB_AGENTS[0].role].decide.side_effect = RuntimeError("private details")
        trace = self.investigate()
        self.assertEqual(trace["status"], "partial")
        self.assertFalse(trace["confirmed"])
        self.assertIsNone(trace["merged_run"])
        outcomes = trace["coordinator"]["outcomes"]
        self.assertEqual(trace["merge_issue"]["code"], "sub_agent_failed")
        self.assertEqual(trace["merge_issue"]["role"], F04_SUB_AGENTS[0].role)
        self.assertIsNone(trace["policy_report"])
        self.assertEqual(outcomes[0]["error"], "RuntimeError")
        self.assertIsNone(outcomes[0]["run"])
        self.assertTrue(outcomes[1]["completed"])
        self.assertEqual(self.replay(trace), trace)

    def test_all_failed_trace_persisted(self):
        self.factory.side_effect = RuntimeError("private details")
        trace = self.investigate()
        self.assertEqual(trace["status"], "failed")
        self.assertFalse(trace["confirmed"])
        self.assertIsNone(trace["merged_run"])
        self.assertEqual(self.replay(trace), trace)

    def test_cross_incident_and_single_agent_trace_isolation(self):
        trace = self.investigate()
        run_id = UUID(trace["coordinator_run_id"])
        self.assertIsNone(repository.find_f04_multi_agent_trace(uuid4(), run_id))
        self.assertIsNone(repository.find_order_config_agent_trace(self.incident.incident_id, run_id))
        self.assertIsNone(repository.find_order_agent_trace(self.incident.incident_id, run_id))

    def test_missing_and_unsupported_incidents_rejected(self):
        with self.assertRaises(IncidentNotFoundError):
            self.investigate(uuid4())
        other = Incident(uuid4(), "inventory-worker", "not F04")
        repository.save_incident(other)
        with self.assertRaises(AgentSkillConfigurationError):
            self.investigate(other.incident_id)
        self.factory.assert_not_called()

    def test_wrong_skill_and_verified_incident_rejected(self):
        coordinator = self.coordinator()
        verification = verify_f04_multi_agent(self.incident, coordinator)
        self.assertTrue(verification.confirmed)
        for skills, diagnosis in (
            (("f02",), verification.verified_diagnosis),
            (("f04",), replace(verification.verified_diagnosis, incident_id=uuid4())),
        ):
            with self.subTest(skills=skills), self.assertRaises(ValueError):
                repository.save_f04_multi_agent_run(coordinator, merged_run=verification.merged_run,
                    verified_diagnosis=diagnosis, validated_skill_ids=skills)
        self.assertIsNone(repository.find_f04_multi_agent_trace(self.incident.incident_id, coordinator.coordinator_run_id))

    def test_duplicate_run_cannot_overwrite_trace(self):
        coordinator = self.coordinator()
        verified = verify_f04_multi_agent(self.incident, coordinator)
        repository.save_f04_multi_agent_run(coordinator, merged_run=verified.merged_run,
            verified_diagnosis=verified.verified_diagnosis, validated_skill_ids=("f04",))
        with self.assertRaises(sqlite3.IntegrityError):
            repository.save_f04_multi_agent_run(coordinator, merged_run=None,
                verified_diagnosis=None, validated_skill_ids=("f04",))
        trace = repository.find_f04_multi_agent_trace(self.incident.incident_id, coordinator.coordinator_run_id)
        self.assertTrue(trace["confirmed"])


    def test_legacy_trace_without_reports_replayed_without_rewriting(self):
        trace = self.investigate()
        legacy = dict(trace)
        legacy.pop("merge_issue")
        legacy.pop("policy_report")
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            conn.execute(
                "UPDATE order_config_multi_agent_run SET trace_json = ? WHERE coordinator_run_id = ?",
                (json.dumps(legacy), trace["coordinator_run_id"]),
            )
        self.factory.reset_mock()
        replay = self.replay(trace)
        self.assertEqual(replay, dict(legacy, merge_issue=None, policy_report=None))
        self.factory.assert_not_called()
        with closing(sqlite3.connect(repository.DB_PATH)) as conn:
            row = conn.execute(
                "SELECT trace_json FROM order_config_multi_agent_run WHERE coordinator_run_id = ?",
                (trace["coordinator_run_id"],),
            ).fetchone()
        self.assertEqual(json.loads(row[0]), legacy)

    def test_conflicting_merge_and_policy_reports_rejected(self):
        coordinator = self.coordinator()
        verified = verify_f04_multi_agent(self.incident, coordinator)
        issue = EvidenceIssue(code="sub_agent_failed")
        with self.assertRaisesRegex(ValueError, "Conflicting evidence merge result"):
            repository.save_f04_multi_agent_run(
                coordinator, merged_run=verified.merged_run,
                verified_diagnosis=verified.verified_diagnosis, validated_skill_ids=("f04",),
                merge_issue=issue, policy_report=verified.policy_report,
            )
        self.assertIsNone(repository.find_f04_multi_agent_trace(
            self.incident.incident_id, coordinator.coordinator_run_id))

    def test_inconsistent_policy_reports_rejected(self):
        coordinator = self.coordinator()
        verified = verify_f04_multi_agent(self.incident, coordinator)
        report = verified.policy_report
        for invalid, message in (
            (replace(report, verified_diagnosis=None), "Policy diagnosis mismatch"),
            (replace(report, reason="configuration_conflict"), "Policy confirmation mismatch"),
            (replace(report, evidence_call_ids=("fabricated",)), "Invalid policy evidence references"),
            (replace(report, evidence_call_ids=()), "Verified policy evidence mismatch"),
        ):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                repository.save_f04_multi_agent_run(
                    coordinator, merged_run=verified.merged_run,
                    verified_diagnosis=verified.verified_diagnosis, validated_skill_ids=("f04",),
                    policy_report=invalid,
                )
        self.assertIsNone(repository.find_f04_multi_agent_trace(
            self.incident.incident_id, coordinator.coordinator_run_id))

    def test_missing_rejection_reason_rejected(self):
        coordinator = self.coordinator()
        with self.assertRaisesRegex(ValueError, "Missing policy rejection reason"):
            repository.save_f04_multi_agent_run(
                coordinator, merged_run=None, verified_diagnosis=None, validated_skill_ids=("f04",),
                policy_report=policy.F04PolicyReport(),
            )

    def test_policy_report_without_merged_evidence_rejected(self):
        coordinator = self.coordinator()
        with self.assertRaisesRegex(ValueError, "Policy report requires merged evidence"):
            repository.save_f04_multi_agent_run(
                coordinator, merged_run=None, verified_diagnosis=None, validated_skill_ids=("f04",),
                policy_report=policy.F04PolicyReport(reason="configuration_conflict"),
            )


    def build_recovery(self, trace):
        return recovery_service.build_order_config_multi_agent_recovery_plan(
            self.incident.incident_id, UUID(trace["coordinator_run_id"]),
        )

    def replace_stored_trace(self, trace):
        # Modify only the isolated test database to exercise the read-time gate.
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            conn.execute(
                "UPDATE order_config_multi_agent_run SET trace_json = ? WHERE coordinator_run_id = ?",
                (json.dumps(trace), trace["coordinator_run_id"]),
            )

    def test_confirmed_multi_agent_builds_pending_plan_without_side_effects(self):
        trace = self.investigate()
        mocks = (self.factory, self.metrics, self.config, self.logs, *self.models.values())
        for mock in mocks:
            mock.reset_mock()
        plan = self.build_recovery(trace)
        self.assertEqual(plan.status, "pending_approval")
        self.assertEqual(plan.incident_id, self.incident.incident_id)
        self.assertEqual(plan.affected_service, "order-api")
        self.assertEqual(plan.action, ORDER_CONFIG_RECOVERY_ACTION)
        self.assertIn(trace["coordinator_run_id"], plan.reason)
        self.assertIn("version 2 to version 1", plan.reason)
        self.assertIsNone(repository.find_recovery_plan(plan.plan_id))
        self.assertEqual(repository.list_incident_recovery_plans(self.incident.incident_id), [])
        self.assertEqual(self.replay(trace), trace)
        for mock in mocks:
            self.assertEqual(mock.mock_calls, [])

    def test_unconfirmed_multi_agent_cannot_build_plan(self):
        self.metrics.get_order_config_window.return_value = replace(self.window, dispatch_config_valid=True)
        trace = self.investigate()
        self.assertFalse(trace["confirmed"])
        with self.assertRaises(RecoveryNotNeededError):
            self.build_recovery(trace)

    def test_partial_multi_agent_cannot_build_plan(self):
        self.models[F04_SUB_AGENTS[0].role].decide.side_effect = RuntimeError("test failure")
        trace = self.investigate()
        self.assertEqual(trace["status"], "partial")
        with self.assertRaises(RecoveryNotNeededError):
            self.build_recovery(trace)

    def test_multi_agent_plan_requires_correct_incident_and_run(self):
        trace = self.investigate()
        run_id = UUID(trace["coordinator_run_id"])
        other = Incident(uuid4(), "order-api", "Another incident")
        unsupported = Incident(uuid4(), "inventory-worker", "Another service")
        repository.save_incident(other)
        repository.save_incident(unsupported)
        build = recovery_service.build_order_config_multi_agent_recovery_plan
        with self.assertRaises(IncidentNotFoundError):
            build(uuid4(), run_id)
        for incident_id, source in (
            (other.incident_id, run_id),
            (unsupported.incident_id, run_id),
            (self.incident.incident_id, uuid4()),
        ):
            with self.subTest(incident_id=incident_id, source=source), self.assertRaises(RecoveryNotNeededError):
                build(incident_id, source)

    def test_multi_agent_plan_rejects_expired_or_future_evidence(self):
        trace = self.investigate()
        for offset in (121, -1):
            with self.subTest(offset=offset), patch.object(recovery_service, "datetime", wraps=datetime) as clock:
                clock.now.return_value = self.at(offset)
                with self.assertRaisesRegex(RecoveryNotNeededError, "evidence expired"):
                    self.build_recovery(trace)

    def test_multi_agent_plan_rejects_legacy_and_conflicting_reports(self):
        trace = self.investigate()
        for change in ("legacy", "merge_issue", "policy_rejected", "policy_mismatch", "evidence_ids", "merged_status"):
            invalid = deepcopy(trace)
            if change == "legacy":
                invalid.pop("policy_report")
                invalid.pop("merge_issue")
            elif change == "merge_issue":
                invalid["merge_issue"] = {"code": "sub_agent_failed"}
            elif change == "policy_rejected":
                invalid["policy_report"]["reason"] = "configuration_conflict"
            elif change == "policy_mismatch":
                invalid["policy_report"]["verified_diagnosis"]["rollback_version"] = 999
            elif change == "evidence_ids":
                invalid["policy_report"]["evidence_call_ids"] = ["fabricated"]
            elif change == "merged_status":
                invalid["merged_run"]["status"] = "timed_out"
            self.replace_stored_trace(invalid)
            with self.subTest(change=change), self.assertRaises(RecoveryNotNeededError):
                self.build_recovery(trace)
        self.assertEqual(repository.list_incident_recovery_plans(self.incident.incident_id), [])

    def test_multi_agent_plan_reuses_f04_action_and_version_guard(self):
        trace = self.investigate()
        for change in ("suggested_action", "rollback_version", "error_count"):
            invalid = deepcopy(trace)
            if change == "suggested_action":
                invalid["merged_run"]["diagnosis"]["suggested_action"] = ORDER_CONFIG_RECOVERY_ACTION
            elif change == "rollback_version":
                invalid["verified_diagnosis"]["rollback_version"] = 2
                invalid["policy_report"]["verified_diagnosis"]["rollback_version"] = 2
            else:
                invalid["verified_diagnosis"]["log_error_count"] = 0
                invalid["policy_report"]["verified_diagnosis"]["log_error_count"] = 0
            self.replace_stored_trace(invalid)
            with self.subTest(change=change), self.assertRaises(RecoveryNotNeededError):
                self.build_recovery(trace)
        self.assertEqual(repository.list_incident_recovery_plans(self.incident.incident_id), [])


    def propose_recovery(self, trace):
        return recovery_service.propose_order_config_multi_agent_recovery(
            self.incident.incident_id, UUID(trace["coordinator_run_id"]),
        )

    def test_multi_agent_recovery_plan_persisted_with_source(self):
        trace = self.investigate()
        run_id = UUID(trace["coordinator_run_id"])
        mocks = (self.factory, self.metrics, self.config, self.logs, *self.models.values())
        for mock in mocks:
            mock.reset_mock()
        plan = self.propose_recovery(trace)
        self.assertEqual(plan.status, "pending_approval")
        self.assertEqual(plan.action, ORDER_CONFIG_RECOVERY_ACTION)
        repository.init_db()
        self.assertEqual(repository.find_recovery_plan(plan.plan_id), plan)
        self.assertEqual(repository.find_order_config_multi_agent_recovery_source(plan.plan_id), run_id)
        self.assertIsNone(repository.find_order_config_recovery_source(plan.plan_id))
        self.assertIsNone(repository.find_order_recovery_source(plan.plan_id))
        self.assertEqual(repository.list_incident_recovery_plans(self.incident.incident_id), [plan])
        events = repository.list_incident_plan_events(self.incident.incident_id)
        self.assertEqual([(event.plan_id, event.event_type) for event in events],
                         [(plan.plan_id, "plan_created")])
        self.assertEqual(self.replay(trace), trace)
        for mock in mocks:
            self.assertEqual(mock.mock_calls, [])

    def test_multi_agent_recovery_proposal_is_idempotent(self):
        trace = self.investigate()
        first = self.propose_recovery(trace)
        second = self.propose_recovery(trace)
        self.assertEqual(first, second)
        self.assertEqual(repository.list_incident_recovery_plans(self.incident.incident_id), [first])
        self.assertEqual(len(repository.list_incident_plan_events(self.incident.incident_id)), 1)

    def test_concurrent_multi_agent_recovery_proposals_create_only_one_plan(self):
        trace = self.investigate()
        run_id = UUID(trace["coordinator_run_id"])
        candidates = [self.build_recovery(trace) for _ in range(4)]
        barrier = Barrier(len(candidates), timeout=10)

        def save(candidate):
            barrier.wait()
            return repository.save_order_config_multi_agent_recovery_plan(candidate, run_id)

        with ThreadPoolExecutor(max_workers=len(candidates)) as executor:
            results = list(executor.map(save, candidates))

        self.assertEqual(len({plan.plan_id for plan in results}), 1)
        self.assertTrue(all(plan == results[0] for plan in results))
        self.assertEqual(repository.list_incident_recovery_plans(self.incident.incident_id), [results[0]])
        self.assertEqual(len(repository.list_incident_plan_events(self.incident.incident_id)), 1)
        self.assertEqual(repository.find_order_config_multi_agent_recovery_source(results[0].plan_id), run_id)

    def test_multi_agent_source_insert_failure_rolls_back_plan_and_event(self):
        trace = self.investigate()
        candidate = self.build_recovery(trace)
        # Force the last write to fail in the isolated SQLite database.
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            conn.execute("""
                CREATE TRIGGER reject_multi_agent_source
                BEFORE INSERT ON order_config_multi_agent_recovery_source
                BEGIN
                    SELECT RAISE(ABORT, 'simulated source insert failure');
                END
            """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "simulated source insert failure"):
            repository.save_order_config_multi_agent_recovery_plan(
                candidate, UUID(trace["coordinator_run_id"]),
            )
        self.assertIsNone(repository.find_recovery_plan(candidate.plan_id))
        self.assertIsNone(repository.find_order_config_multi_agent_recovery_source(candidate.plan_id))
        self.assertEqual(repository.list_incident_plan_events(self.incident.incident_id), [])
        self.assertEqual(repository.list_incident_recovery_plans(self.incident.incident_id), [])
        self.assertEqual(self.replay(trace), trace)

    def test_multi_agent_recovery_repository_rejects_wrong_source(self):
        trace = self.investigate()
        candidate = self.build_recovery(trace)
        run_id = UUID(trace["coordinator_run_id"])
        other = Incident(uuid4(), "order-api", "Different incident")
        repository.save_incident(other)
        for plan, source in (
            (candidate, uuid4()),
            (replace(candidate, incident_id=other.incident_id), run_id),
        ):
            with self.subTest(source=source, incident=plan.incident_id), self.assertRaises(ValueError):
                repository.save_order_config_multi_agent_recovery_plan(plan, source)
        self.assertIsNone(repository.find_recovery_plan(candidate.plan_id))
        self.assertEqual(repository.list_incident_recovery_plans(other.incident_id), [])
        self.assertEqual(repository.list_incident_plan_events(self.incident.incident_id), [])

    def test_multi_agent_recovery_repository_rejects_untrusted_trace(self):
        trace = self.investigate()
        candidate = self.build_recovery(trace)
        run_id = UUID(trace["coordinator_run_id"])
        for change in ("unconfirmed", "legacy", "conflicting_policy", "invalid_references"):
            invalid = deepcopy(trace)
            if change == "unconfirmed":
                invalid["confirmed"] = False
            elif change == "legacy":
                invalid.pop("policy_report")
            elif change == "conflicting_policy":
                invalid["policy_report"]["reason"] = "configuration_conflict"
            else:
                invalid["policy_report"]["evidence_call_ids"] = ["fabricated"]
            self.replace_stored_trace(invalid)
            with self.subTest(change=change), self.assertRaises(ValueError):
                repository.save_order_config_multi_agent_recovery_plan(candidate, run_id)
        self.assertIsNone(repository.find_recovery_plan(candidate.plan_id))
        self.assertEqual(repository.list_incident_plan_events(self.incident.incident_id), [])

    def test_multi_agent_recovery_repository_rejects_invalid_plan(self):
        trace = self.investigate()
        candidate = self.build_recovery(trace)
        run_id = UUID(trace["coordinator_run_id"])
        for invalid in (
            replace(candidate, status="approved"),
            replace(candidate, action="resume_worker"),
            replace(candidate, affected_service="inventory-worker"),
        ):
            with self.subTest(plan=invalid), self.assertRaises(ValueError):
                repository.save_order_config_multi_agent_recovery_plan(invalid, run_id)
        self.assertEqual(repository.list_incident_recovery_plans(self.incident.incident_id), [])

    def test_multi_agent_recovery_source_lookup_checks_incident_scope(self):
        trace = self.investigate()
        plan = self.propose_recovery(trace)
        self.assertIsNone(repository.find_order_config_multi_agent_recovery_source(uuid4()))
        other = Incident(uuid4(), "order-api", "Unrelated incident")
        repository.save_incident(other)
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            conn.execute(
                "UPDATE order_config_multi_agent_recovery_source SET incident_id = ? WHERE plan_id = ?",
                (str(other.incident_id), str(plan.plan_id)),
            )
        self.assertIsNone(repository.find_order_config_multi_agent_recovery_source(plan.plan_id))


    def test_multi_agent_approved_plan_executes_verified_rollback_once(self):
        trace = self.investigate()
        plan = self.propose_recovery(trace)
        approved = recovery_service.approve_recovery_plan(plan.plan_id)
        self.assertEqual(approved.status, "approved")
        worker, order = Mock(), Mock()
        result = recovery_service.execute_recovery_plan(plan.plan_id, worker, order)
        self.assertEqual(result.status, "executed")
        evidence = trace["verified_diagnosis"]
        order.rollback_config.assert_called_once_with(
            expected_version=evidence["faulty_version"],
            expected_changed_at=evidence["faulty_changed_at"],
            rollback_version=evidence["rollback_version"],
            rollback_changed_at=evidence["rollback_changed_at"],
        )
        self.assertEqual(worker.mock_calls, [])
        run = repository.find_recovery_run(plan.plan_id)
        self.assertEqual(run.operation, ORDER_CONFIG_RECOVERY_ACTION)
        self.assertEqual(run.status.value, "succeeded")
        events = repository.list_incident_plan_events(self.incident.incident_id)
        self.assertEqual([event.event_type for event in events[:3]],
                         ["plan_created", "plan_approved", "execution_started"])
        with self.assertRaises(RecoveryPlanNotExecutableError):
            recovery_service.execute_recovery_plan(plan.plan_id, worker, order)
        self.assertEqual(order.rollback_config.call_count, 1)

    def test_multi_agent_executor_requires_approval_and_adapter(self):
        plan = self.propose_recovery(self.investigate())
        worker, order = Mock(), Mock()
        with self.assertRaises(RecoveryPlanNotExecutableError):
            recovery_service.execute_recovery_plan(plan.plan_id, worker, order)
        self.assertFalse(repository.claim_order_config_recovery(plan.plan_id)[1])
        order.rollback_config.assert_not_called()
        recovery_service.approve_recovery_plan(plan.plan_id)
        with self.assertRaises(RecoveryPlanNotExecutableError):
            recovery_service.execute_recovery_plan(plan.plan_id, worker)
        self.assertEqual(repository.find_recovery_plan(plan.plan_id).status, "approved")

    def test_multi_agent_approval_and_execution_recheck_evidence_age(self):
        plan = self.propose_recovery(self.investigate())
        with patch.object(recovery_service, "datetime", wraps=datetime) as clock:
            clock.now.return_value = self.at(121)
            with self.assertRaisesRegex(RecoveryPlanNotPendingError, "expired"):
                recovery_service.approve_recovery_plan(plan.plan_id)
        self.assertEqual(repository.find_recovery_plan(plan.plan_id).status, "pending_approval")
        recovery_service.approve_recovery_plan(plan.plan_id)
        order = Mock()
        with patch.object(recovery_service, "datetime", wraps=datetime) as clock:
            clock.now.return_value = self.at(121)
            with self.assertRaisesRegex(RecoveryPlanNotExecutableError, "expired"):
                recovery_service.execute_recovery_plan(plan.plan_id, Mock(), order)
        order.rollback_config.assert_not_called()
        self.assertEqual(repository.find_recovery_plan(plan.plan_id).status, "approved")

    def test_multi_agent_dual_source_rejected_by_service_and_atomic_gate(self):
        plan = self.propose_recovery(self.investigate())
        # Deliberately create a conflicting binding in the isolated test database.
        def insert_conflicting_source():
            with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
                conn.execute("INSERT INTO order_config_recovery_source VALUES (?, ?, ?)",
                             (str(plan.plan_id), str(self.incident.incident_id), str(uuid4())))
        insert_conflicting_source()
        with self.assertRaises(RecoveryPlanNotPendingError):
            recovery_service.approve_recovery_plan(plan.plan_id)
        self.assertFalse(repository.approve_pending_plan(plan.plan_id)[1])
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            conn.execute("DELETE FROM order_config_recovery_source WHERE plan_id = ?", (str(plan.plan_id),))
        recovery_service.approve_recovery_plan(plan.plan_id)
        insert_conflicting_source()
        order = Mock()
        with self.assertRaises(RecoveryPlanNotExecutableError):
            recovery_service.execute_recovery_plan(plan.plan_id, Mock(), order)
        self.assertFalse(repository.claim_order_config_recovery(plan.plan_id)[1])
        order.rollback_config.assert_not_called()

    def test_multi_agent_atomic_claim_rejects_corrupt_source_json(self):
        trace = self.investigate()
        plan = self.propose_recovery(trace)
        recovery_service.approve_recovery_plan(plan.plan_id)
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            conn.execute("UPDATE order_config_multi_agent_run SET trace_json = ? WHERE coordinator_run_id = ?",
                         ("{invalid-json", trace["coordinator_run_id"]))
        returned, claimed = repository.claim_order_config_recovery(plan.plan_id)
        self.assertFalse(claimed)
        self.assertEqual(returned.status, "approved")
        self.assertIsNone(repository.find_recovery_run(plan.plan_id))

    def test_multi_agent_executor_preserves_unknown_outcome(self):
        plan = self.propose_recovery(self.investigate())
        recovery_service.approve_recovery_plan(plan.plan_id)
        order = Mock()
        order.rollback_config.side_effect = URLError("simulated connection failure")
        with self.assertRaises(RecoveryExecutionUnknownError):
            recovery_service.execute_recovery_plan(plan.plan_id, Mock(), order)
        self.assertEqual(repository.find_recovery_plan(plan.plan_id).status, "execution_unknown")
        self.assertEqual(repository.find_recovery_run(plan.plan_id).status.value, "failed")
        with self.assertRaises(RecoveryPlanNotExecutableError):
            recovery_service.execute_recovery_plan(plan.plan_id, Mock(), order)
        self.assertEqual(order.rollback_config.call_count, 1)

    def test_concurrent_multi_agent_approval_and_execution_have_one_winner(self):
        plan = self.propose_recovery(self.investigate())
        def approve(_):
            try:
                return recovery_service.approve_recovery_plan(plan.plan_id).status
            except RecoveryPlanNotPendingError:
                return "rejected"
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(approve, range(2))), ["approved", "rejected"])
        order, worker = Mock(), Mock()
        def execute(_):
            try:
                return recovery_service.execute_recovery_plan(plan.plan_id, worker, order).status
            except RecoveryPlanNotExecutableError:
                return "rejected"
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(execute, range(2))), ["executed", "rejected"])
        self.assertEqual(order.rollback_config.call_count, 1)

    def test_multi_agent_executor_rejects_source_removed_after_approval(self):
        plan = self.propose_recovery(self.investigate())
        recovery_service.approve_recovery_plan(plan.plan_id)
        with closing(sqlite3.connect(repository.DB_PATH)) as conn, conn:
            conn.execute("DELETE FROM order_config_multi_agent_recovery_source WHERE plan_id = ?", (str(plan.plan_id),))
        order = Mock()
        with self.assertRaises(RecoveryPlanNotExecutableError):
            recovery_service.execute_recovery_plan(plan.plan_id, Mock(), order)
        self.assertFalse(repository.claim_order_config_recovery(plan.plan_id)[1])
        order.rollback_config.assert_not_called()
        self.assertEqual(repository.find_recovery_plan(plan.plan_id).status, "approved")
