"""F04 metric-window validation and conservative version attribution."""

from datetime import datetime, timezone
from unittest import TestCase
from unittest.mock import patch

from aegis.apps.ops.adapters.prometheus import PrometheusMetricsReader


class OrderConfigMetricsReaderTest(TestCase):
    def setUp(self):
        self.reader = PrometheusMetricsReader("http://127.0.0.1:9090")
        self.end = datetime.now(timezone.utc).timestamp()
        self.timestamps = [self.end - 55 + i * 5 for i in range(12)]
        self.series = [
            self._series("up", [1] * 12),
            self._series("aegis_order_config_version", [1] * 4 + [2] * 8),
            self._series("aegis_order_dispatch_config_valid", [1] * 4 + [0] * 8),
            self._series("aegis_order_dispatch_config_errors_total",
                         [0, 0, 0, 0, 1, 2, 3, 4, 5, 6, 7, 8]),
            self._series("aegis_order_dispatch_config_errors_created",
                         [self.end - 120] * 12),
        ]

    def _series(self, name, values):
        metric = {"__name__": name, "instance": "127.0.0.1:8002", "job": "order-api"}
        if name != "up":
            metric["service"] = "order-api"
        return {"metric": metric, "values": [
            [timestamp, str(value)]
            for timestamp, value in zip(self.timestamps, values)
        ]}

    def _read(self):
        with patch.object(self.reader, "_query_series", return_value=self.series):
            return self.reader.get_order_config_window("order-api")

    def test_current_version_errors_conservatively_attributed(self):
        result = self._read()
        self.assertEqual(result.version, 2)
        self.assertFalse(result.dispatch_config_valid)
        self.assertEqual(result.config_error_count, 8)
        self.assertEqual(result.current_version_error_count, 7)
        self.assertEqual(result.observed_seconds, 55)

    def test_recovered_version_does_not_inherit_previous_errors(self):
        self.series[1]["values"][-2][1] = "3"
        self.series[1]["values"][-1][1] = "3"
        self.series[2]["values"][-2][1] = "1"
        self.series[2]["values"][-1][1] = "1"
        self.series[3]["values"][-1][1] = "7"
        result = self._read()
        self.assertTrue(result.dispatch_config_valid)
        self.assertEqual(result.version, 3)
        self.assertEqual(result.current_version_error_count, 0)
        self.assertEqual(result.config_error_count, 7)

    def test_reject_counter_reset_even_when_total_is_increasing(self):
        self.series[4]["values"][-1][1] = str(self.end - 1)
        with self.assertRaisesRegex(ValueError, "reset"):
            self._read()

    def test_reject_invalid_state_change_with_same_version(self):
        self.series[2]["values"][-1][1] = "1"
        with self.assertRaisesRegex(ValueError, "without a new version"):
            self._read()

    def test_reject_missing_or_unhealthy_metrics(self):
        self.series[0]["values"][-1][1] = "0"
        with self.assertRaises(LookupError):
            self._read()
        self.series.pop()
        with self.assertRaises(LookupError):
            self._read()
