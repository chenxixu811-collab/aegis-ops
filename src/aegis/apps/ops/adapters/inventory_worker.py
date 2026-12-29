import json
from uuid import UUID
from urllib.request import Request, urlopen

class InventoryWorkerClient:
    """调用本地模拟Worker的恢复接口"""
    
    def __init__(self,base_url:str) -> None:
        self.base_url = base_url.rstrip("/")
    
    def resume_consumption(self) -> None:
        # 与在 Worker Swagger 中执行 Resume 使用同一个接口。
        request = Request(
            f"{self.base_url}/worker/resume",
            method="POST",
        )
        
        with urlopen(request,timeout=3) as response:
            payload = json.load(response)
            
         # 用 Worker 返回的状态确认消费已经解除暂停。
        if payload.get("paused") is not False:
            raise RuntimeError("Worker did not confirm that consumption resumed")
    
    def restore_processing_config(self) -> None:
        """将模拟 Worker 的处理延迟恢复为正常基线。"""
        request = Request(
            f"{self.base_url}/worker/processing-delay",
            data=json.dumps({"delay_ms": 0}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="PUT",
        )

        with urlopen(request, timeout=3) as response:
            payload = json.load(response)

        if not isinstance(payload, dict):
            raise RuntimeError("Worker returned an invalid processing config")

        delay_ms = payload.get("delay_ms")
        if type(delay_ms) is not int or delay_ms != 0:
            raise RuntimeError("Worker did not confirm that delay_ms was restored to 0")
      
    def enqueue_task(self, task_id: UUID) -> None:
        """向 Worker 提交指定编号的库存处理任务。"""

        request = Request(
            f"{self.base_url}/tasks/{task_id}",
            method="PUT",
        )

        with urlopen(request, timeout=3) as response:
            payload = json.load(response)

        if not isinstance(payload, dict):
            raise RuntimeError("Worker returned an invalid response")

        if payload.get("task_id") != str(task_id):
            raise RuntimeError(
                "Worker did not confirm the requested task ID"
            )  