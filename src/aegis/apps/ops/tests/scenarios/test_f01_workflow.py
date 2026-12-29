from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from aegis.apps.ops import repository, service
from aegis.harness.tools import ToolRegistry


class F01TestDependencies:
    """提供固定的指标，并记录恢复动作被调用了几次。"""

    def __init__(self):
        self.pending_tasks = 2
        self.paused = True
        self.resume_calls = 0

    def get_pending_tasks(self, service: str) -> int:
        return self.pending_tasks

    def is_consumption_paused(self, service: str) -> bool:
        return self.paused

    def resume_consumption(self) -> None:
        self.resume_calls += 1
        self.paused = False


class F01WorkflowTest(TestCase):
    def test_f01_recovery_workflow(self):
        # 让项目的仓储函数都使用本轮测试专属的 SQLite 文件。
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "f01_test.sqlite3"
            with patch.object(repository, "DB_PATH", db_path):
                self.check_workflow()

    def check_workflow(self):
        repository.init_db()
        worker = F01TestDependencies()
        tools = ToolRegistry()
        tools.register("read_pending_tasks", worker.get_pending_tasks)

        # 创建事故，采集证据并生成待审批计划。
        incident = service.create_incident(
            "inventory-worker", "F01 automated integration test"
        )
        evidence = service.collect_incident_backlog(incident.incident_id, tools)
        plan = service.propose_backlog_recovery(incident.incident_id, worker)
        self.assertEqual(plan.status, "pending_approval")

        # 未审批时必须拦截，Worker 调用次数应为 0。
        with self.assertRaises(service.RecoveryPlanNotExecutableError):
            service.execute_recovery_plan(plan.plan_id, worker)
        self.assertEqual(worker.resume_calls, 0)

        approved = service.approve_recovery_plan(plan.plan_id)
        self.assertEqual(approved.status, "approved")
        executed = service.execute_recovery_plan(plan.plan_id, worker)
        self.assertEqual(executed.status, "executed")

        # 重复请求也必须拦截，Worker 总调用次数应为 1。
        with self.assertRaises(service.RecoveryPlanNotExecutableError):
            service.execute_recovery_plan(plan.plan_id, worker)
        self.assertEqual(worker.resume_calls, 1)

        # 先检查仍有任务，再模拟队列排空并检查一次。
        draining = service.verify_recovery_plan(plan.plan_id, worker)
        self.assertEqual(draining.outcome, "draining")
        worker.pending_tasks = 0
        recovered = service.verify_recovery_plan(plan.plan_id, worker)
        self.assertEqual(recovered.outcome, "recovered")

        # 通过事故概览业务函数，把已保存的记录重新查出来。
        _, evidence_items, plans, events = service.get_incident_overview(
            incident.incident_id
        )
        self.assertEqual(
            [item.evidence_id for item in evidence_items],
            [evidence.evidence_id],
        )

        saved_plan, run, verifications = plans[0]
        self.assertEqual(saved_plan.plan_id, plan.plan_id)
        self.assertIsNotNone(run)
        self.assertEqual(run.status.value, "succeeded")
        self.assertEqual(
            [item.outcome for item in verifications],
            ["draining", "recovered"],
        )
        self.assertEqual(
            [event.event_type for event in events],
            [
                "plan_created",
                "plan_approved",
                "execution_started",
                "execution_succeeded",
            ],
        )