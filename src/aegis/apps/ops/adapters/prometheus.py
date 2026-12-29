import json
from decimal import Decimal
from urllib.parse import urlencode
from urllib.request import urlopen
from datetime import datetime, timezone

from ..domain import (
    WorkerProcessingSnapshot,
    ConnectionPoolSnapshot,
    OrderRequestWindow,
    ConnectionPoolWaitWindow,
    OrderConfigWindow,
)

class PrometheusMetricsReader:
    def __init__(self, base_url: str) -> None:
        self.base_url = base_url.rstrip("/")

    def _query_series(self, query: str) -> list[dict]:
        """执行一次 PromQL 查询，返回时间序列。"""
        params = urlencode({"query": query})
        url = f"{self.base_url}/api/v1/query?{params}"

        with urlopen(url, timeout=3) as response:
            payload = json.load(response)

        if payload["status"] != "success":
            raise RuntimeError("Prometheus query failed")

        return payload["data"]["result"]

    def _query_single_value(self, query: str) -> Decimal:
        """读取查询返回的唯一数值。"""
        results = self._query_series(query)

        if len(results) != 1:
            raise LookupError(
                f"Expected one metric series, found {len(results)}"
            )

        _, raw_value = results[0]["value"]
        return Decimal(raw_value)

    def get_pending_tasks(self, service: str) -> int:
        service_label = json.dumps(service, ensure_ascii=False)
        query = f"sum(aegis_pending_tasks{{service={service_label}}})"
        count = self._query_single_value(query)

        if not count.is_finite() or count < 0 or count != count.to_integral_value():
            raise ValueError(f"Invalid pending-task count: {count}")

        return int(count)

    def is_consumption_paused(self, service: str) -> bool:
        service_label = json.dumps(service, ensure_ascii=False)
        query = f"aegis_worker_consumption_paused{{service={service_label}}}"
        paused = self._query_single_value(query)

        # 只有 0 和 1 是有效状态。缺失指标会在查询时抛出异常。
        if not paused.is_finite() or paused not in (0, 1):
            raise ValueError(f"Invalid consumption pause state: {paused}")

        return paused == 1
    
    def get_task_completion_rate(self, service: str) -> float:
        """返回最近 1 分钟内的任务完成速率，单位为条/秒。"""
        label = json.dumps(service, ensure_ascii=False)
        prefix = "aegis_worker_task_processing_duration_seconds"
        query = f"rate({prefix}_count{{service={label}}}[1m])"

        rate = self._query_single_value(query)
        if not rate.is_finite() or rate < 0:
            raise ValueError(f"Invalid completion rate: {rate}")

        return float(rate)

    def get_mean_task_duration_seconds(self, service: str) -> float:
        """返回最近 1 分钟内已完成任务的平均处理时长，单位为秒。"""
        label = json.dumps(service, ensure_ascii=False)
        prefix = "aegis_worker_task_processing_duration_seconds"
        duration_rate = f"rate({prefix}_sum{{service={label}}}[1m])"
        count_rate = f"rate({prefix}_count{{service={label}}}[1m])"
        query = f"{duration_rate} / ({count_rate} > 0)"

        mean = self._query_single_value(query)
        if not mean.is_finite() or mean < 0:
            raise ValueError(f"Invalid mean task duration: {mean}")

        return float(mean)
    
    def get_task_processing_snapshot(
        self, service: str
    ) -> WorkerProcessingSnapshot:
        label = json.dumps(service, ensure_ascii=False)
        prefix = "aegis_worker_task_processing_duration_seconds"
        count_name = f"{prefix}_count"
        sum_name = f"{prefix}_sum"
        created_name = f"{prefix}_created"
        query = (
            f'{{__name__=~"{count_name}|{sum_name}|{created_name}",'
            f'service={label}}}[15s]'
        )

        latest = {}
        for item in self._query_series(query):
            name = item["metric"]["__name__"]
            if name in latest:
                raise LookupError(f"Expected one series for {name}")
            latest[name] = item["values"][-1]

        if not {count_name, sum_name, created_name} <= latest.keys():
            raise LookupError("Missing recent task processing samples")

        count_time, raw_count = latest[count_name]
        sum_time, raw_sum = latest[sum_name]
        created_sample_time, raw_created = latest[created_name]
        if not count_time == sum_time == created_sample_time:
            raise LookupError("Processing metrics were not scraped together")

        count = Decimal(raw_count)
        total = Decimal(raw_sum)
        created = Decimal(raw_created)

        if not count.is_finite() or count < 0 or count != count.to_integral_value():
            raise ValueError(f"Invalid completed task count: {count}")
        if not total.is_finite() or total < 0:
            raise ValueError(f"Invalid processing time sum: {total}")
        if not created.is_finite() or created <= 0 or created > Decimal(str(count_time)):
            raise ValueError("Invalid histogram creation time")

        return WorkerProcessingSnapshot(
            sampled_at=datetime.fromtimestamp(count_time, tz=timezone.utc),
            completed_tasks=int(count),
            total_processing_seconds=float(total),
            histogram_created_at=float(created),
        )
        
    def get_connection_pool_snapshot(
        self,
        service: str,
    ) -> ConnectionPoolSnapshot:
        """读取最近一次健康抓取的连接池状态。"""

        if service != "order-api":
            raise ValueError("Unsupported connection pool service")

        query = (
            '{__name__=~"aegis_order_pool_slots|up",'
            'job="order-api"}[15s]'
        )

        expected_states = {
            "capacity",
            "active",
            "reserved",
            "available",
        }

        samples = {}
        health_sample = None
        instances = set()

        for item in self._query_series(query):
            metric = item["metric"]
            name = metric["__name__"]

            instances.add(metric["instance"])

            timestamp, raw_value = item["values"][-1]

            value = Decimal(raw_value)

            if not value.is_finite():
                raise ValueError("Invalid metric value")

            if name == "up":
                if health_sample is not None:
                    raise LookupError("Duplicate health metric")

                health_sample = (timestamp, value)
                continue

            if metric.get("service") != service:
                raise LookupError("Unexpected metric service")

            state = metric["state"]

            if state not in expected_states or state in samples:
                raise LookupError("Unexpected or duplicate pool state")

            if value < 0 or value != value.to_integral_value():
                raise ValueError("Invalid connection pool count")

            samples[state] = (timestamp, int(value))

        if set(samples) != expected_states:
            raise LookupError("Missing connection pool metrics")

        if len(instances) != 1:
            raise LookupError("Expected one Order API instance")

        if health_sample is None or health_sample[1] != 1:
            raise LookupError("Order API scrape is unavailable")

        sampled_timestamp = health_sample[0]

        if any(
            timestamp != sampled_timestamp
            for timestamp, _ in samples.values()
        ):
            raise LookupError("Pool metrics were not scraped together")

        sampled_at = datetime.fromtimestamp(
            sampled_timestamp,
            tz=timezone.utc,
        )

        age = (
            datetime.now(timezone.utc) - sampled_at
        ).total_seconds()

        if not 0 <= age <= 15:
            raise LookupError("Connection pool metrics are stale")

        counts = {
            state: value
            for state, (_, value) in samples.items()
        }

        if (
            counts["capacity"] <= 0
            or counts["active"]
            + counts["reserved"]
            + counts["available"]
            != counts["capacity"]
        ):
            raise ValueError("Inconsistent connection pool metrics")

        return ConnectionPoolSnapshot(
            sampled_at=sampled_at,
            capacity=counts["capacity"],
            active=counts["active"],
            reserved=counts["reserved"],
            available=counts["available"],
        )
        
    def _read_order_metric_window(
        self,
        service: str,
        metric_names: set[str],
        outcomes: set[str],
    ) -> tuple[dict, list, datetime, datetime]:
        """读取并校验订单服务的指标观察窗口。"""

        if service != "order-api":
            raise ValueError("Unsupported order metric service")

        names = "|".join(sorted(metric_names | {"up"}))

        query = (
            f'{{__name__=~"{names}",'
            'job="order-api"}[60s]'
        )

        series = {}
        instances = set()

        for item in self._query_series(query):
            metric = item["metric"]
            name = metric["__name__"]
            instances.add(metric["instance"])

            if name == "up":
                key = ("up", "")
            else:
                if metric.get("service") != service:
                    raise LookupError("Unexpected metric service")

                outcome = metric.get("outcome", "")
                
                if outcome not in outcomes:
                    raise LookupError("Unexpected metric outcome")

                key = (name, outcome)

            if key in series:
                raise LookupError("Duplicate metric series")

            series[key] = item["values"]

        expected = {("up", "")}

        for name in metric_names:
            for outcome in outcomes:
                expected.add((name, outcome))

        if set(series) != expected or len(instances) != 1:
            raise LookupError("Missing or ambiguous order metrics")

        health = series[("up", "")]
        timestamps = [timestamp for timestamp, _ in health]

        if len(timestamps) < 2:
            raise LookupError("Insufficient metric samples")

        if any(Decimal(value) != 1 for _, value in health):
            raise LookupError("Order API scrape unavailable")

        duration = timestamps[-1] - timestamps[0]

        if not 45 <= duration <= 60:
            raise LookupError("Insufficient observation window")

        if any(
            not 0 < end - start <= 15
            for start, end in zip(timestamps, timestamps[1:])
        ):
            raise LookupError("Unexpected scrape interval")

        started_at = datetime.fromtimestamp(
            timestamps[0],
            tz=timezone.utc,
        )

        ended_at = datetime.fromtimestamp(
            timestamps[-1],
            tz=timezone.utc,
        )

        age = (
            datetime.now(timezone.utc) - ended_at
        ).total_seconds()

        if not 0 <= age <= 15:
            raise LookupError("Order metrics are stale")

        for samples in series.values():
            if [timestamp for timestamp, _ in samples] != timestamps:
                raise LookupError("Order metrics were not aligned")

        return series, timestamps, started_at, ended_at
    
    def get_order_request_window(
        self,
        service: str,
    ) -> OrderRequestWindow:
        """读取最近 60 秒范围内的业务请求统计。"""

        if service != "order-api":
            raise ValueError("Unsupported order request service")

        prefix = "aegis_order_business_requests"
        total_name = f"{prefix}_total"
        created_name = f"{prefix}_created"

        outcomes = {
            "success",
            "pool_exhausted",
            "other_error",
        }
        
        series, timestamps, started_at, ended_at = (
            self._read_order_metric_window(
                service=service,
                metric_names={total_name, created_name},
                outcomes=outcomes,
            )
        )

        counts = {}

        for outcome in outcomes:
            totals = [
                Decimal(value)
                for _, value in series[(total_name, outcome)]
            ]

            created = [
                Decimal(value)
                for _, value in series[(created_name, outcome)]
            ]

            if any(
                not value.is_finite()
                or value < 0
                or value != value.to_integral_value()
                for value in totals
            ):
                raise ValueError("Invalid request counter")

            if any(
                not value.is_finite() or value <= 0
                for value in created
            ):
                raise ValueError("Invalid counter creation time")

            if created[0] > Decimal(str(timestamps[0])):
                raise ValueError("Invalid counter creation time")

            # 服务重启或 Counter 重置时，拒绝使用该窗口。
            if len(set(created)) != 1 or any(
                current < previous
                for previous, current in zip(totals, totals[1:])
            ):
                raise ValueError("Request counter was reset")

            counts[outcome] = int(totals[-1] - totals[0])

        return OrderRequestWindow(
            started_at=started_at,
            ended_at=ended_at,
            success_count=counts["success"],
            pool_exhausted_count=counts["pool_exhausted"],
            other_error_count=counts["other_error"],
        )
        
    def get_connection_pool_wait_window(
        self,
        service: str,
    ) -> ConnectionPoolWaitWindow:
        """读取近期数据库连接等待时间统计。"""

        prefix = "aegis_order_pool_wait_seconds"

        count_name = f"{prefix}_count"
        sum_name = f"{prefix}_sum"
        created_name = f"{prefix}_created"

        outcomes = {"acquired", "timeout"}

        series, timestamps, started_at, ended_at = (
            self._read_order_metric_window(
                service=service,
                metric_names={
                    count_name,
                    sum_name,
                    created_name,
                },
                outcomes=outcomes,
            )
        )

        statistics = {}

        for outcome in outcomes:
            counts = [
                Decimal(value)
                for _, value in series[(count_name, outcome)]
            ]

            sums = [
                Decimal(value)
                for _, value in series[(sum_name, outcome)]
            ]

            created = [
                Decimal(value)
                for _, value in series[(created_name, outcome)]
            ]

            # 检查观察次数是否为非负整数。
            if any(
                not value.is_finite()
                or value < 0
                or value != value.to_integral_value()
                for value in counts
            ):
                raise ValueError("Invalid histogram count")

            # 检查累计等待时间是否合法。
            if any(
                not value.is_finite() or value < 0
                for value in sums
            ):
                raise ValueError("Invalid histogram sum")

            # 检查 Histogram 创建时间。
            if any(
                not value.is_finite() or value <= 0
                for value in created
            ):
                raise ValueError("Invalid histogram creation time")

            if created[0] > Decimal(str(timestamps[0])):
                raise ValueError("Invalid histogram creation time")

            # 检查服务重启或累计指标重置。
            if len(set(created)) != 1:
                raise ValueError("Histogram was reset")

            for values in (counts, sums):
                if any(
                    current < previous
                    for previous, current in zip(values, values[1:])
                ):
                    raise ValueError("Histogram counter decreased")

            count_delta = int(counts[-1] - counts[0])
            sum_delta = sums[-1] - sums[0]

            if count_delta == 0 and sum_delta != 0:
                raise ValueError("Inconsistent histogram metrics")

            statistics[outcome] = (
                count_delta,
                float(sum_delta),
            )

        return ConnectionPoolWaitWindow(
            started_at=started_at,
            ended_at=ended_at,
            acquired_count=statistics["acquired"][0],
            acquired_wait_seconds=statistics["acquired"][1],
            timeout_count=statistics["timeout"][0],
            timeout_wait_seconds=statistics["timeout"][1],
        )

    def get_order_config_window(
        self,
        service: str,
    ) -> OrderConfigWindow:
        """读取并校验订单服务配置指标。"""

        version_name = "aegis_order_config_version"

        valid_name = (
            "aegis_order_dispatch_config_valid"
        )

        total_name = (
            "aegis_order_dispatch_config_errors_total"
        )

        created_name = (
            "aegis_order_dispatch_config_errors_created"
        )

        series, timestamps, started_at, ended_at = (
            self._read_order_metric_window(
                service=service,
                metric_names={
                    version_name,
                    valid_name,
                    total_name,
                    created_name,
                },
                outcomes={""},
            )
        )

        versions = [
            Decimal(value)
            for _, value in series[(version_name, "")]
        ]

        valid_states = [
            Decimal(value)
            for _, value in series[(valid_name, "")]
        ]

        totals = [
            Decimal(value)
            for _, value in series[(total_name, "")]
        ]

        created = [
            Decimal(value)
            for _, value in series[(created_name, "")]
        ]

        if any(
            not value.is_finite()
            or value < 1
            or value != value.to_integral_value()
            for value in versions
        ):
            raise ValueError(
                "Invalid configuration version"
            )

        if any(
            not value.is_finite()
            or value not in (0, 1)
            for value in valid_states
        ):
            raise ValueError(
                "Invalid configuration validity state"
            )

        if any(
            not value.is_finite()
            or value < 0
            or value != value.to_integral_value()
            for value in totals
        ):
            raise ValueError(
                "Invalid configuration error counter"
            )

        if any(
            not value.is_finite() or value <= 0
            for value in created
        ):
            raise ValueError(
                "Invalid counter creation time"
            )

        if (
            len(set(created)) != 1
            or created[0] > Decimal(str(timestamps[0]))
        ):
            raise ValueError(
                "Configuration error counter was reset"
            )

        for previous, current in zip(
            totals,
            totals[1:],
        ):
            if current < previous:
                raise ValueError(
                    "Configuration error counter decreased"
                )

        for index in range(1, len(versions)):
            if versions[index] < versions[index - 1]:
                raise ValueError(
                    "Configuration version decreased"
                )

            if (
                versions[index] == versions[index - 1]
                and valid_states[index]
                != valid_states[index - 1]
            ):
                raise ValueError(
                    "Configuration changed without a new version"
                )

        current_version = versions[-1]

        start_index = versions.index(
            current_version
        )

        return OrderConfigWindow(
            started_at=started_at,
            ended_at=ended_at,
            version=int(current_version),
            dispatch_config_valid=bool(
                valid_states[-1]
            ),
            config_error_count=int(
                totals[-1] - totals[0]
            ),
            current_version_error_count=int(
                totals[-1] - totals[start_index]
            ),
            current_version_first_sample_at=(
                datetime.fromtimestamp(
                    timestamps[start_index],
                    tz=timezone.utc,
                )
            ),
        )