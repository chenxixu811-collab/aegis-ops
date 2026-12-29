import json

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4
from aegis.apps.ops.simulation.connection_pool import (
    SimulatedConnectionPool,
)
from fastapi.testclient import TestClient

from aegis.apps.ops.simulation import (
    order_api,
    order_event_log,
    order_store,
)


class OrderApiTest(TestCase):

    def setUp(self):
        directory = self.enterContext(
            TemporaryDirectory()
        )

        # 每个测试使用独立的日志文件，避免污染真实业务日志。
        self.log_path = Path(directory) / "test_order_api.jsonl"

        self.enterContext(
            patch.object(
                order_event_log,
                "LOG_PATH",
                self.log_path,
            )
        )

        self.enterContext(
            patch.object(
                order_store,
                "DB_PATH",
                Path(directory) / "test_orders.sqlite3",
            )
        )

        self.enterContext(
            patch.object(
                order_api.worker_client,
                "enqueue_task",
                return_value=None,
            )
        )

        self.client = self.enterContext(
            TestClient(order_api.app)
        )

    def test_complete_order(self):
        response = self.client.post(
            "/orders",
            json={
                "sku": "SKU-001",
                "quantity": 2,
            },
        )

        self.assertEqual(response.status_code, 201)

        order = response.json()
        order_id = order["order_id"]
        task_id = order["task_id"]

        self.assertEqual(order["status"], "pending")

        response = self.client.put(
            f"/tasks/{task_id}/completion"
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["status"],
            "completed",
        )

        repeated = self.client.put(
            f"/tasks/{task_id}/completion"
        )

        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(
            repeated.json(),
            response.json(),
        )

        stored = self.client.get(
            f"/orders/{order_id}"
        )

        self.assertEqual(
            stored.json()["status"],
            "completed",
        )

    def test_unknown_task_completion(self):
        response = self.client.put(
            f"/tasks/{uuid4()}/completion"
        )

        self.assertEqual(response.status_code, 404)
        
    def test_connection_pool_exhaustion_and_recovery(self):
        pool = SimulatedConnectionPool(
            capacity=4,
            timeout_seconds=0.01,
        )

        with patch.object(
            order_api,
            "connection_pool",
            pool,
        ):
            response = self.client.post(
                "/orders",
                json={
                    "sku": "SKU-TEST",
                    "quantity": 1,
                },
            )

            self.assertEqual(response.status_code, 201)

            order_id = response.json()["order_id"]
            task_id = response.json()["task_id"]

            # 注入连接池耗尽故障。
            pool.set_reserved_slots(4)

            # 尝试创建新订单。
            response = self.client.post(
                "/orders",
                json={
                    "sku": "SKU-BLOCKED",
                    "quantity": 1,
                },
            )

            self.assertEqual(response.status_code, 503)

            self.assertEqual(
                response.json()["detail"]["code"],
                "connection_pool_exhausted",
            )

            # 已有订单查询也会因为连接池耗尽而失败。
            response = self.client.get(
                f"/orders/{order_id}"
            )

            self.assertEqual(response.status_code, 503)

            # 重新派发与完成通知同样受连接池限制。
            response = self.client.put(
                f"/orders/{order_id}/dispatch"
            )

            self.assertEqual(response.status_code, 503)

            response = self.client.put(
                f"/tasks/{task_id}/completion"
            )

            self.assertEqual(response.status_code, 503)

            # 只有故障注入之前的订单成功派发。
            self.assertEqual(
                order_api.worker_client.enqueue_task.call_count,
                1,
            )

            # 解除故障。
            pool.set_reserved_slots(0)

            response = self.client.get(
                f"/orders/{order_id}"
            )

            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response.json()["status"],
                "pending",
            )

            response = self.client.put(
                f"/tasks/{task_id}/completion"
            )

            self.assertEqual(response.status_code, 200)
            self.assertEqual(
                response.json()["status"],
                "completed",
            )

            self.assertEqual(
                pool.snapshot()["active"],
                0,
            )

    def test_pool_exhaustion_structured_logs(self):
        pool = SimulatedConnectionPool(
            capacity=4,
            timeout_seconds=0.01,
        )

        with patch.object(
            order_api,
            "connection_pool",
            pool,
        ):
            response = self.client.post(
                "/orders",
                json={
                    "sku": "SKU-LOG-TEST",
                    "quantity": 1,
                },
            )

            self.assertEqual(response.status_code, 201)

            order_id = response.json()["order_id"]

            pool.set_reserved_slots(4)

            response = self.client.get(
                f"/orders/{order_id}"
            )

            self.assertEqual(response.status_code, 503)

        records = [
            json.loads(line)
            for line in self.log_path.read_text(
                encoding="utf-8"
            ).splitlines()
        ]

        self.assertEqual(
            [record["event"] for record in records],
            [
                "connection_acquired",
                "order_dispatched",
                "request_completed",
                "pool_wait_timeout",
                "connection_pool_exhausted",
                "request_failed",
            ],
        )

        self.assertEqual(
            records[-1]["outcome"],
            "pool_exhausted",
        )
        self.assertEqual(records[1]["dispatch_target"], "inventory-worker")
