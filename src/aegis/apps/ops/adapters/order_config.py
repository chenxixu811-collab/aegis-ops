from datetime import datetime, timezone
from typing import Literal
from urllib.request import urlopen

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
)


class OrderConfigRevision(BaseModel):
    """从 Order API 接收的配置版本快照。"""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
    )

    version: int = Field(
        ge=1,
        strict=True,
    )

    dispatch_target: Literal[
        "inventory-worker",
        "unavailable-worker",
    ]

    changed_at: AwareDatetime


class OrderConfigReader:
    """只读订单服务配置历史适配器。"""

    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    def read_order_config_history(
        self,
        service: str,
    ) -> dict[str, JsonValue]:

        if service != "order-api":
            raise ValueError(
                "Unsupported configuration service"
            )

        url = (
            f"{self.base_url}"
            "/simulation/config/history"
        )

        with urlopen(url, timeout=3) as response:
            raw = response.read(65537)

        if len(raw) > 65536:
            raise ValueError(
                "Configuration history is too large"
            )

        history = TypeAdapter(
            tuple[OrderConfigRevision, ...]
        ).validate_json(raw)

        if not history:
            raise LookupError(
                "Configuration history is empty"
            )

        observed_at = datetime.now(timezone.utc)

        for index, revision in enumerate(
            history,
            start=1,
        ):
            if revision.version != index:
                raise ValueError(
                    "Invalid configuration version history"
                )

            if revision.changed_at > observed_at:
                raise ValueError(
                    "Invalid configuration timestamp"
                )

        for previous, current in zip(
            history,
            history[1:],
        ):
            if current.changed_at < previous.changed_at:
                raise ValueError(
                    "Configuration timestamps are unordered"
                )

        return {
            "service": service,
            "observed_at": observed_at.isoformat(),
            "current_version": history[-1].version,
            "history": [
                item.model_dump(mode="json")
                for item in history
            ],
        }