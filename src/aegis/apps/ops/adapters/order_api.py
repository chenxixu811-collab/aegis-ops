import json

from urllib.request import Request, urlopen
from .order_config import OrderConfigRevision
from uuid import UUID

class OrderApiClient:
    """向订单服务回传库存任务的处理结果。"""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    def complete_task(self, task_id: UUID) -> None:
        request = Request(
            f"{self.base_url}/tasks/{task_id}/completion",
            method="PUT",
        )

        with urlopen(request, timeout=3) as response:
            payload = json.load(response)

        if not isinstance(payload, dict):
            raise RuntimeError(
                "Order API returned an invalid response"
            )

        if payload.get("task_id") != str(task_id):
            raise RuntimeError(
                "Order API returned an unexpected task ID"
            )

        if payload.get("status") != "completed":
            raise RuntimeError(
                "Order API did not confirm task completion"
            )


    def release_pool_reservations(
        self, *, expected_capacity: int, expected_reserved_slots: int,
    ) -> None:
        """Clear matching simulations only; never release active connections."""
        request = Request(
            f"{self.base_url}/simulation/connection-pool/recovery",
            data=json.dumps({
                "expected_capacity": expected_capacity,
                "expected_reserved_slots": expected_reserved_slots,
            }).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="PUT",
        )
        with urlopen(request, timeout=3) as response:
            payload = json.load(response)
        if (
            not isinstance(payload, dict)
            or type(payload.get("reserved")) is not int or payload["reserved"] != 0
            or type(payload.get("capacity")) is not int or payload["capacity"] != expected_capacity
        ):
            raise RuntimeError("Order API did not confirm release of simulated reservations")
        
    def rollback_config(
        self,
        *,
        expected_version: int,
        expected_changed_at: str,
        rollback_version: int,
        rollback_changed_at: str,
    ) -> None:
        """请求 Order API 执行受限制的配置回滚。"""

        request = Request(
            f"{self.base_url}/simulation/config/rollback",
            data=json.dumps({
                "expected_version": expected_version,
                "expected_changed_at": expected_changed_at,
                "rollback_version": rollback_version,
                "rollback_changed_at": rollback_changed_at,
            }).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
            },
            method="PUT",
        )

        with urlopen(request, timeout=3) as response:
            raw = response.read(65537)

        if len(raw) > 65536:
            raise RuntimeError(
                "Rollback response is too large"
            )

        restored = OrderConfigRevision.model_validate_json(raw)

        # 确认服务端返回了预期的正确配置。
        if (
            restored.version != expected_version + 1
            or restored.dispatch_target != "inventory-worker"
        ):
            raise RuntimeError(
                "Order API did not confirm configuration rollback"
            )
