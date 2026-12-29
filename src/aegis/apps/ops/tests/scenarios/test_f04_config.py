"""F04 configuration fault integration scenarios using isolated service state."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import UUID

from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families

from aegis.apps.ops.simulation import order_api, order_event_log, order_store
from aegis.apps.ops.simulation.connection_pool import SimulatedConnectionPool
from aegis.apps.ops.simulation.order_config import OrderConfigManager


class F04ConfigTest(TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(
            patch.object(order_store, "DB_PATH", directory / "orders.sqlite3")
        )
        self.enterContext(
            patch.object(order_event_log, "LOG_PATH", directory / "orders.jsonl")
        )
        self.enterContext(
            patch.object(order_api, "order_config_manager", OrderConfigManager())
        )
        self.enterContext(
            patch.object(order_api, "connection_pool", SimulatedConnectionPool())
        )
        self.enqueue = self.enterContext(
            patch.object(order_api.worker_client, "enqueue_task", return_value=None)
        )
        self.client = self.enterContext(TestClient(order_api.app))

    def _update(self, target, expected_version):
        return self.client.put(
            "/simulation/config",
            json={"dispatch_target": target, "expected_version": expected_version},
        )

    def _create(self):
        return self.client.post("/orders", json={"sku": "SKU-F04", "quantity": 1})

    def _inject(self):
        response = self._update("unavailable-worker", 1)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["version"], 2)

    def test_healthy_config_dispatches_order(self):
        config = self.client.get("/simulation/config")
        self.assertEqual(config.status_code, 200)
        self.assertEqual(config.json()["version"], 1)
        self.assertEqual(config.json()["dispatch_target"], "inventory-worker")

        order = self._create()
        self.assertEqual(order.status_code, 201, order.text)
        self.enqueue.assert_called_once_with(UUID(order.json()["task_id"]))

    def test_fault_blocks_dispatch_but_orders_and_pool_remain_available(self):
        existing = self._create().json()
        self.enqueue.reset_mock()
        self._inject()

        failed = self._create()
        self.assertEqual(failed.status_code, 503, failed.text)
        detail = failed.json()["detail"]
        self.assertEqual(detail["code"], "invalid_dispatch_target")
        self.assertEqual(detail["config_version"], 2)
        self.enqueue.assert_not_called()

        for order_id in (existing["order_id"], detail["order_id"]):
            response = self.client.get(f"/orders/{order_id}")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["status"], "pending")

        pool = self.client.get("/simulation/connection-pool").json()
        self.assertEqual(pool["reserved"], 0)
        self.assertEqual(pool["available"], pool["capacity"])

    def test_stale_version_rejected_without_mutating_history(self):
        self._inject()
        rejected = self._update("inventory-worker", 1)
        self.assertEqual(rejected.status_code, 409, rejected.text)
        history = self.client.get("/simulation/config/history").json()
        self.assertEqual([x["version"] for x in history], [1, 2])
        self.assertEqual(history[-1]["dispatch_target"], "unavailable-worker")

    def test_arbitrary_target_rejected(self):
        rejected = self._update("unknown-target", 1)
        self.assertEqual(rejected.status_code, 422, rejected.text)
        self.assertEqual(self.client.get("/simulation/config").json()["version"], 1)

    def _rollback_payload(self):
        initial, faulty = self.client.get("/simulation/config/history").json()
        return {
            "expected_version": faulty["version"],
            "expected_changed_at": faulty["changed_at"],
            "rollback_version": initial["version"],
            "rollback_changed_at": initial["changed_at"],
        }

    def test_controlled_rollback_preserves_history_and_rejects_replay(self):
        self._inject()
        payload = self._rollback_payload()
        response = self.client.put("/simulation/config/rollback", json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["version"], 3)
        self.assertEqual(response.json()["dispatch_target"], "inventory-worker")
        replay = self.client.put("/simulation/config/rollback", json=payload)
        self.assertEqual(replay.status_code, 409, replay.text)
        history = self.client.get("/simulation/config/history").json()
        self.assertEqual([item["version"] for item in history], [1, 2, 3])
        self.assertEqual(history[1]["dispatch_target"], "unavailable-worker")
        events = [json.loads(line) for line in order_event_log.LOG_PATH.read_text(encoding="utf-8").splitlines()]
        rollback = [event for event in events if event.get("rollback_from_version") == 1]
        self.assertEqual(len(rollback), 1)
        self.assertEqual(rollback[0]["config_version"], 3)
        self.assertEqual(rollback[0]["previous_config_version"], 2)

    def test_rollback_rejects_mismatched_change_times(self):
        self._inject()
        payload = self._rollback_payload()
        for field in ("expected_changed_at", "rollback_changed_at"):
            with self.subTest(field=field):
                bad = dict(payload, **{field: "2000-01-01T00:00:00Z"})
                response = self.client.put("/simulation/config/rollback", json=bad)
                self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.client.get("/simulation/config").json()["version"], 2)

    def test_manual_config_restore_allows_retry_without_duplicate_order(self):
        self._inject()
        failed = self._create()
        self.assertEqual(failed.status_code, 503)
        detail = failed.json()["detail"]
        self.enqueue.assert_not_called()

        restored = self._update("inventory-worker", 2)
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(restored.json()["version"], 3)
        history = self.client.get("/simulation/config/history").json()
        self.assertEqual([x["version"] for x in history], [1, 2, 3])
        self.assertEqual(history[0]["dispatch_target"], history[2]["dispatch_target"])

        retried = self.client.put(f"/orders/{detail['order_id']}/dispatch")
        self.assertEqual(retried.status_code, 200, retried.text)
        self.assertEqual(retried.json()["order_id"], detail["order_id"])
        self.assertEqual(retried.json()["task_id"], detail["task_id"])
        self.enqueue.assert_called_once_with(UUID(detail["task_id"]))

        completed = self.client.put(f"/tasks/{detail['task_id']}/completion")
        self.assertEqual(completed.status_code, 200, completed.text)
        self.assertEqual(completed.json()["status"], "completed")


    def _metric_samples(self):
        response = self.client.get("/metrics")
        self.assertEqual(response.status_code, 200)
        return {
            (sample.name, tuple(sorted(sample.labels.items()))): sample.value
            for family in text_string_to_metric_families(response.text)
            for sample in family.samples
        }

    def test_metrics_track_config_fault_and_restore(self):
        labels = (("service", "order-api"),)
        version = ("aegis_order_config_version", labels)
        valid = ("aegis_order_dispatch_config_valid", labels)
        errors = ("aegis_order_dispatch_config_errors_total", labels)
        other = (
            "aegis_order_business_requests_total",
            (("outcome", "other_error"), ("service", "order-api")),
        )
        baseline = self._metric_samples()
        self.assertEqual(baseline[version], 1)
        self.assertEqual(baseline[valid], 1)

        self._inject()
        self.assertEqual(self._create().status_code, 503)
        fault = self._metric_samples()
        self.assertEqual(fault[version], 2)
        self.assertEqual(fault[valid], 0)
        self.assertEqual(fault[errors] - baseline[errors], 1)
        self.assertEqual(fault[other] - baseline[other], 1)

        self.assertEqual(self._update("inventory-worker", 2).status_code, 200)
        restored = self._metric_samples()
        self.assertEqual(restored[version], 3)
        self.assertEqual(restored[valid], 1)
        self.assertEqual(restored[errors], fault[errors])

    def test_logs_record_real_changes_and_fault_version(self):
        self._inject()
        self.assertEqual(self._update("unavailable-worker", 2).status_code, 200)
        self.assertEqual(self._update("inventory-worker", 1).status_code, 409)
        self.assertEqual(self._create().status_code, 503)
        self.assertEqual(self._update("inventory-worker", 2).status_code, 200)

        records = [
            json.loads(line)
            for line in order_event_log.LOG_PATH.read_text(encoding="utf-8").splitlines()
        ]
        changes = [r for r in records if r["event"] == "configuration_changed"]
        self.assertEqual(
            [(r["previous_config_version"], r["config_version"], r["dispatch_target"])
             for r in changes],
            [(1, 2, "unavailable-worker"), (2, 3, "inventory-worker")],
        )
        faults = [r for r in records if r["event"] == "invalid_dispatch_target"]
        self.assertEqual(len(faults), 1)
        self.assertEqual(faults[0]["config_version"], 2)
        self.assertEqual(faults[0]["outcome"], "config_error")
        self.assertEqual(faults[0]["dispatch_target"], "unavailable-worker")
