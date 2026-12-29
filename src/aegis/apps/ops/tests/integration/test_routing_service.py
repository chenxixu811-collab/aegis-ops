"""Preflight routing through the real incident repository and a controlled metrics reader."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, call, patch
from urllib.error import URLError
from uuid import uuid4

from aegis.apps.ops import repository
from aegis.apps.ops.application import routing_service
from aegis.apps.ops.application.errors import IncidentNotFoundError
from aegis.apps.ops.domain import ConnectionPoolSnapshot, Incident, OrderConfigWindow
from aegis.apps.ops.metrics import OrderConfigMetricsReader


class RoutingServiceTest(TestCase):
    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(repository, "DB_PATH", directory / "routing.sqlite3"))
        repository.init_db()
        self.now = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
        self.clock = self.enterContext(patch.object(routing_service, "datetime", wraps=datetime))
        self.clock.now.return_value = self.now
        self.incident = self.create_incident("order-api")
        self.metrics = Mock(spec=OrderConfigMetricsReader)
        self.pool = ConnectionPoolSnapshot(self.at(-2), 4, 0, 0, 4)
        self.config = OrderConfigWindow(self.at(-55), self.now, 2, True, 0, 0, self.at(-35))
        self.exhausted = replace(self.pool, reserved=4, available=0)
        self.invalid_config = replace(self.config, dispatch_config_valid=False,
                                      config_error_count=8, current_version_error_count=7)
        self.metrics.get_connection_pool_snapshot.return_value = self.pool
        self.metrics.get_order_config_window.return_value = self.config

    def at(self, offset):
        return self.now + timedelta(seconds=offset)

    def create_incident(self, service):
        incident = Incident(uuid4(), service, "Investigate service")
        repository.save_incident(incident)
        return incident

    def route(self, incident=None):
        return routing_service.route_incident((incident or self.incident).incident_id, self.metrics)

    def assert_order_reads(self):
        self.assertEqual(self.metrics.mock_calls, [
            call.get_connection_pool_snapshot("order-api"),
            call.get_order_config_window("order-api"),
        ])

    def assert_unavailable(self, result, source):
        self.assertEqual(result.target, "manual_review")
        self.assertFalse(result.dispatchable)
        self.assertEqual(result.reason, "observations_unavailable")
        self.assertEqual(result.failed_observation, source)
        self.assertEqual(result.candidates, ())
        self.assertIsNone(result.pool_snapshot)
        self.assertIsNone(result.config_window)
        self.assertEqual(result.evaluated_at, self.now)
        self.assertEqual(result.incident_id, self.incident.incident_id)

    def test_unknown_incident_rejected_before_metrics(self):
        with self.assertRaises(IncidentNotFoundError):
            routing_service.route_incident(uuid4(), self.metrics)
        self.assertEqual(self.metrics.mock_calls, [])

    def test_inventory_and_unsupported_services_skip_order_metrics(self):
        inventory = self.route(self.create_incident("inventory-worker"))
        unsupported = self.route(self.create_incident("unknown-service"))
        self.assertEqual(inventory.target, "backlog_agent")
        self.assertEqual(inventory.candidates, ("f01", "f03"))
        self.assertTrue(inventory.dispatchable)
        self.assertEqual(unsupported.target, "manual_review")
        self.assertEqual(unsupported.reason, "unsupported_service")
        self.assertEqual(self.metrics.mock_calls, [])

    def test_f02_preflight_reads_current_pool_and_config_once(self):
        self.metrics.get_connection_pool_snapshot.return_value = self.exhausted
        result = self.route()
        self.assertEqual(result.target, "order_pool_agent")
        self.assertEqual(result.candidates, ("f02",))
        self.assertEqual(result.pool_snapshot, self.exhausted)
        self.assertEqual(result.config_window, self.config)
        self.assertIsNone(result.failed_observation)
        self.assert_order_reads()
        self.assertEqual(repository.find_incident(self.incident.incident_id).status, "open")
        self.assertEqual(repository.list_incident_recovery_plans(self.incident.incident_id), [])

    def test_f04_preflight_routes_to_multi_agent(self):
        self.metrics.get_order_config_window.return_value = self.invalid_config
        result = self.route()
        self.assertEqual(result.target, "order_config_multi_agent")
        self.assertEqual(result.candidates, ("f04",))
        self.assertEqual(result.config_window, self.invalid_config)
        self.assertIsNone(result.failed_observation)
        self.assert_order_reads()

    def test_healthy_or_competing_faults_do_not_dispatch(self):
        healthy = self.route()
        self.assertEqual(healthy.reason, "no_matching_signal")
        self.assertFalse(healthy.dispatchable)
        self.metrics.reset_mock()
        self.metrics.get_connection_pool_snapshot.return_value = self.exhausted
        self.metrics.get_order_config_window.return_value = self.invalid_config
        conflicting = self.route()
        self.assertEqual(conflicting.reason, "multiple_fault_signals")
        self.assertEqual(conflicting.candidates, ("f02", "f04"))
        self.assertFalse(conflicting.dispatchable)
        self.assert_order_reads()

    def test_pool_failure_stops_preflight_before_config_query(self):
        for error in (URLError("private upstream address"), TimeoutError("timeout"),
                      LookupError("missing sample"), ValueError("bad metric"),
                      RuntimeError("query failed"), ArithmeticError("bad count"),
                      TypeError("malformed payload")):
            with self.subTest(error=type(error).__name__):
                self.metrics.reset_mock()
                self.metrics.get_connection_pool_snapshot.side_effect = error
                result = self.route()
                self.assert_unavailable(result, "pool_snapshot")
                self.metrics.get_connection_pool_snapshot.assert_called_once_with("order-api")
                self.metrics.get_order_config_window.assert_not_called()
                self.assertNotIn(str(error), repr(result))

    def test_config_failure_blocks_routing_even_with_exhausted_pool(self):
        self.metrics.get_connection_pool_snapshot.return_value = self.exhausted
        self.metrics.get_order_config_window.side_effect = URLError("private query detail")
        result = self.route()
        self.assert_unavailable(result, "config_window")
        self.assert_order_reads()
        self.assertNotIn("private query detail", repr(result))

    def test_evaluation_clock_is_read_after_both_metrics(self):
        events = []
        def read_pool(service):
            events.append("pool")
            return self.exhausted
        def read_config(service):
            events.append("config")
            return self.config
        def evaluate_time(tz):
            events.append("clock")
            self.assertEqual(tz, timezone.utc)
            return self.now
        self.metrics.get_connection_pool_snapshot.side_effect = read_pool
        self.metrics.get_order_config_window.side_effect = read_config
        self.clock.now.side_effect = evaluate_time
        result = self.route()
        self.assertEqual(events, ["pool", "config", "clock"])
        self.assertEqual(result.evaluated_at, self.now)
        self.assertEqual(result.target, "order_pool_agent")

    def test_returned_missing_and_malformed_observations_use_router_reasons(self):
        for pool, reason in ((None, "missing_observations"), ({}, "invalid_observations")):
            with self.subTest(reason=reason):
                self.metrics.get_connection_pool_snapshot.return_value = pool
                result = self.route()
                self.assertFalse(result.dispatchable)
                self.assertEqual(result.reason, reason)
                self.assertIsNone(result.failed_observation)

    def test_stale_observations_not_treated_as_reader_failure(self):
        self.metrics.get_connection_pool_snapshot.return_value = replace(self.exhausted, sampled_at=self.at(-31))
        result = self.route()
        self.assertEqual(result.reason, "stale_observations")
        self.assertFalse(result.dispatchable)
        self.assertIsNone(result.failed_observation)
        self.assert_order_reads()

    def test_unexpected_exception_is_not_silently_converted_to_route(self):
        self.metrics.get_connection_pool_snapshot.side_effect = AssertionError("unexpected programming error")
        with self.assertRaises(AssertionError):
            self.route()
        self.metrics.get_order_config_window.assert_not_called()
