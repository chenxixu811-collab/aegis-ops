import json
import socket
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from textwrap import dedent
from threading import Thread
from time import monotonic, sleep
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

import uvicorn

from aegis.apps.ops import api, repository
from aegis.apps.ops.mcp_integration import metrics_client
from aegis.harness.model_client import FinalDiagnosis, ToolCall
from aegis.harness.tools import ToolRegistry


class F01HttpTest(TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(
            patch.object(repository, "DB_PATH", Path(directory) / "f01_http.sqlite3")
        )

        # 证据采集走工具注册表。让读取工具主动报告指标缺失。
        tools = ToolRegistry()
        tools.register(
            "read_pending_tasks",
            Mock(side_effect=LookupError("metric missing")),
        )

        # 生成计划走 metrics_reader，给它一组满足创建条件的指标。
        metrics = Mock()
        metrics.get_pending_tasks.return_value = 2
        metrics.is_consumption_paused.return_value = True

        self.worker = Mock()
        self.worker.resume_consumption.side_effect = TimeoutError("reply timed out")
        self.enterContext(
            patch.multiple(
                api,
                tools=tools,
                metrics_reader=metrics,
                worker_client=self.worker,
            )
        )

        # 端口 0 表示由系统分配端口，避免占用日常使用的 8000。
        listener = self.enterContext(socket.socket())
        listener.bind(("127.0.0.1", 0))
        self.base_url = f"http://127.0.0.1:{listener.getsockname()[1]}"

        config = uvicorn.Config(
            api.app, log_level="warning", lifespan="on", ws="none"
        )
        server = uvicorn.Server(config)
        thread = Thread(
            target=server.run, kwargs={"sockets": [listener]}, daemon=True
        )
        thread.start()
        self.addCleanup(self.stop_server, server, thread)

        deadline = monotonic() + 5
        while not server.started and thread.is_alive() and monotonic() < deadline:
            sleep(0.02)
        self.assertTrue(server.started, "Test API did not start")

    def stop_server(self, server, thread):
        server.should_exit = True
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive(), "Test API did not stop")

    def request(self, method, path, payload=None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        request = Request(
            self.base_url + path,
            method=method,
            data=data,
            headers={"Content-Type": "application/json"},
        )
        try:
            response = urlopen(request, timeout=3)
        except HTTPError as error:
            # urllib 会把 4xx、5xx 抛成异常，测试仍需读取状态码和响应体。
            response = error
        with response:
            return response.code, json.load(response)

    def create_incident(self):
        status, body = self.request(
            "POST",
            "/incidents",
            {
                "affected_service": "inventory-worker",
                "summary": "F01 HTTP regression",
            },
        )
        self.assertEqual(status, 201, body)
        return body["incident_id"]

    def test_missing_metric_returns_503(self):
        incident_id = self.create_incident()
        path = f"/incidents/{incident_id}/evidence"

        self.assertEqual(
            self.request("POST", path + "/backlog"),
            (503, {"detail": "Backlog metric is unavailable"}),
        )
        self.assertEqual(self.request("GET", path), (200, []))

    def test_unknown_execution_is_recorded_and_cannot_be_repeated(self):
        incident_id = self.create_incident()
        status, plan = self.request(
            "POST", f"/incidents/{incident_id}/recovery-plans/backlog"
        )
        self.assertEqual(status, 201, plan)
        path = f"/recovery-plans/{plan['plan_id']}"

        self.assertEqual(self.request("POST", path + "/execute")[0], 409)
        self.assertEqual(self.request("POST", path + "/verify")[0], 409)
        self.worker.resume_consumption.assert_not_called()

        self.assertEqual(self.request("POST", path + "/approve")[0], 200)
        self.assertEqual(self.request("POST", path + "/execute")[0], 502)
        self.assertEqual(self.request("POST", path + "/execute")[0], 409)
        self.worker.resume_consumption.assert_called_once()

        with patch.object(
            api.metrics_reader, "is_consumption_paused", return_value=False
        ):
            status, verification = self.request("POST", path + "/verify")
        self.assertEqual(status, 200, verification)
        self.assertEqual(verification["plan_id"], plan["plan_id"])
        self.assertEqual(verification["pending_tasks"], 2)
        self.assertFalse(verification["consumption_paused"])
        self.assertEqual(verification["outcome"], "draining")
        self.worker.resume_consumption.assert_called_once()

        status, overview = self.request("GET", f"/incidents/{incident_id}/overview")
        self.assertEqual(status, 200, overview)

        saved = overview["recovery_plans"][0]
        self.assertEqual(saved["verifications"], [verification])
        self.assertEqual(saved["plan"]["status"], "execution_unknown")
        self.assertEqual(saved["run"]["status"], "failed")
        self.assertEqual(
            [event["event_type"] for event in overview["plan_events"]],
            [
                "plan_created",
                "plan_approved",
                "execution_started",
                "execution_unknown",
            ],
        )

    def test_recovery_and_rule_baseline_twice(self):
        metrics = api.metrics_reader
        rule_tools = ToolRegistry()
        rule_tools.register("read_pending_tasks", metrics.get_pending_tasks)
        self.worker.resume_consumption.side_effect = None
        model = Mock()
        with patch.object(api, "tools", rule_tools), patch.dict(
            api.app.dependency_overrides, {api.get_backlog_model_client: lambda: model}
        ):
            for cycle in range(2):
                with self.subTest(cycle=cycle + 1):
                    metrics.get_pending_tasks.return_value = 8
                    metrics.is_consumption_paused.return_value = True
                    rule_incident = self.create_incident()
                    code, rule = self.request(
                        "POST", f"/incidents/{rule_incident}/workflows/backlog"
                    )
                    self.assertEqual(code, 200, rule)
                    self.assertEqual(rule["diagnosis"]["pending_tasks"], 8)
                    self.assertTrue(rule["diagnosis"]["recommend_resume"])

                    incident = self.create_incident()
                    path = f"/incidents/{incident}/workflows/backlog-agent"
                    model.decide.side_effect = [
                        self.metric_call("backlog-1", "read_pending_tasks"),
                        self.metric_call("pause-1", "read_consumption_paused"),
                        FinalDiagnosis(
                            "8 pending tasks and consumption paused",
                            ("backlog-1", "pause-1"),
                            "resume_worker",
                        ),
                    ]
                    code, agent = self.request("POST", path)
                    self.assertEqual(code, 200, agent)
                    plan = agent["plan"]
                    self.assertEqual(plan["status"], "pending_approval")
                    self.assertEqual(plan["action"], rule["plan"]["action"])
                    self.assertEqual(plan["reason"], rule["plan"]["reason"])

                    code, trace = self.request("GET", f"{path}/{agent['agent_run_id']}")
                    self.assertEqual(code, 200, trace)
                    self.assertEqual(trace["metrics_backend"], "direct")
                    self.assertEqual(trace["plan_id"], plan["plan_id"])
                    self.assertEqual(trace["diagnosis"], agent["diagnosis"])
                    self.assertEqual(
                        [item["output"] for item in trace["tool_results"]], [8, True]
                    )
                    plan_path = f"/recovery-plans/{plan['plan_id']}"
                    self.assertEqual(self.request("POST", plan_path + "/execute")[0], 409)
                    code, approved = self.request("POST", plan_path + "/approve")
                    self.assertEqual(code, 200, approved)
                    self.assertEqual(approved["status"], "approved")
                    code, executed = self.request("POST", plan_path + "/execute")
                    self.assertEqual(code, 200, executed)
                    self.assertEqual(executed["status"], "executed")

                    metrics.is_consumption_paused.return_value = False
                    code, draining = self.request("POST", plan_path + "/verify")
                    self.assertEqual(code, 200, draining)
                    self.assertEqual(draining["outcome"], "draining")
                    metrics.get_pending_tasks.return_value = 0
                    code, verified = self.request("POST", plan_path + "/verify")
                    self.assertEqual(code, 200, verified)
                    self.assertEqual(verified["outcome"], "recovered")
                    self.assertEqual(self.request("POST", plan_path + "/execute")[0], 409)
                    self.assertEqual(self.worker.resume_consumption.call_count, cycle + 1)

                    code, overview = self.request("GET", f"/incidents/{incident}/overview")
                    self.assertEqual(code, 200, overview)
                    self.assertEqual(
                        overview["recovery_plans"][0]["verifications"], [draining, verified]
                    )
                    self.assertEqual(
                        [event["event_type"] for event in overview["plan_events"]],
                        ["plan_created", "plan_approved", "execution_started", "execution_succeeded"],
                    )

    def test_missing_evidence_is_visible_without_a_plan(self):
        incident = self.create_incident()
        path = f"/incidents/{incident}/workflows/backlog-agent"
        api.metrics_reader.is_consumption_paused.side_effect = LookupError("metric missing")
        model = Mock()
        model.decide.side_effect = [
            self.metric_call("backlog-1", "read_pending_tasks"),
            self.metric_call("pause-1", "read_consumption_paused"),
            FinalDiagnosis("Pause state unavailable", ("backlog-1",)),
        ]
        with patch.dict(
            api.app.dependency_overrides, {api.get_backlog_model_client: lambda: model}
        ):
            code, agent = self.request("POST", path)
        self.assertEqual(code, 200, agent)
        self.assertIsNone(agent["plan"])
        code, trace = self.request("GET", f"{path}/{agent['agent_run_id']}")
        self.assertEqual(code, 200, trace)
        self.assertIsNone(trace["plan_id"])
        self.assertEqual(trace["tool_results"][1]["error"]["code"], "tool_failed")
        code, overview = self.request("GET", f"/incidents/{incident}/overview")
        self.assertEqual(code, 200, overview)
        self.assertEqual(overview["recovery_plans"], [])
        self.worker.resume_consumption.assert_not_called()

    def test_resume_after_process_exits(self):
        incident = self.create_incident()
        other_incident = self.create_incident()
        agent_run_id = str(uuid4())
        path = f"/incidents/{incident}/workflows/backlog-agent/{agent_run_id}"
        child = dedent("""
            import os
            import sys
            from pathlib import Path
            from unittest.mock import Mock
            from uuid import UUID
            from aegis.apps.ops import repository, service
            from aegis.harness.model_client import ToolCall

            db, incident, run = sys.argv[1:]
            repository.DB_PATH = Path(db)
            metrics = Mock()
            metrics.get_pending_tasks.return_value = 8
            model = Mock()

            def decide(request):
                if request.tool_results:
                    os._exit(71)
                return ToolCall(
                    call_id="backlog-1", name="read_pending_tasks",
                    arguments={"service": "inventory-worker"},
                )

            model.decide.side_effect = decide
            service.run_backlog_agent(
                UUID(incident), model, metrics, agent_run_id=UUID(run)
            )
        """)
        stopped = subprocess.run(
            [sys.executable, "-B", "-c", child, str(repository.DB_PATH), incident, agent_run_id],
            timeout=15,
        )
        self.assertEqual(stopped.returncode, 71)
        code, checkpoint = self.request("GET", path)
        self.assertEqual(code, 200, checkpoint)
        self.assertEqual(checkpoint["status"], "in_progress")
        self.assertEqual(checkpoint["remaining_model_turns"], 3)
        self.assertEqual(checkpoint["remaining_tool_calls"], 1)
        self.assertEqual(checkpoint["tool_results"][0]["output"], 8)

        model = Mock()
        model.decide.side_effect = [
            self.metric_call("pause-1", "read_consumption_paused"),
            FinalDiagnosis("Paused with backlog", ("backlog-1", "pause-1"), "resume_worker"),
        ]
        other_path = f"/incidents/{other_incident}/workflows/backlog-agent/{agent_run_id}"
        with patch.dict(
            api.app.dependency_overrides, {api.get_backlog_model_client: lambda: model}
        ):
            self.assertEqual(self.request("GET", other_path)[0], 404)
            self.assertEqual(self.request("POST", other_path + "/resume")[0], 404)
            model.decide.assert_not_called()
            code, agent = self.request("POST", path + "/resume")
            self.assertEqual(code, 200, agent)
            self.assertEqual(agent["agent_run_id"], agent_run_id)
            self.assertEqual(agent["plan"]["status"], "pending_approval")
            self.assertEqual(self.request("POST", path + "/resume")[0], 404)
            self.assertEqual(self.request("POST", path.rsplit("/", 1)[0] + f"?agent_run_id={agent_run_id}")[0], 409)

        code, trace = self.request("GET", path)
        self.assertEqual(code, 200, trace)
        self.assertEqual(trace["status"], "completed")
        self.assertEqual(trace["plan_id"], agent["plan"]["plan_id"])
        self.assertIsNone(trace["remaining_tool_calls"])
        self.assertEqual([item["output"] for item in trace["tool_results"]], [8, True])
        self.assertEqual(model.decide.call_count, 2)
        api.metrics_reader.get_pending_tasks.assert_not_called()
        api.metrics_reader.is_consumption_paused.assert_called_once_with(service="inventory-worker")

    def test_mcp_backend_is_preserved_when_session_open_fails_then_resumes(self):
        incident = self.create_incident()
        agent_run_id = str(uuid4())
        start = f"/incidents/{incident}/workflows/backlog-agent"
        trace_path = f"{start}/{agent_run_id}"
        start_with_backend = f"{start}?agent_run_id={agent_run_id}&metrics_backend=mcp"
        model = Mock()
        model.decide.side_effect = [
            self.metric_call("backlog-1", "read_pending_tasks"),
            self.metric_call("pause-1", "read_consumption_paused"),
            FinalDiagnosis(
                "Paused with backlog", ("backlog-1", "pause-1"), "resume_worker"
            ),
        ]
        mcp_reader = Mock()
        mcp_reader.get_pending_tasks.return_value = 8
        mcp_reader.is_consumption_paused.return_value = True

        with patch.dict(
            api.app.dependency_overrides, {api.get_backlog_model_client: lambda: model}
        ), patch.object(
            metrics_client, "open_mcp_metrics_reader", side_effect=OSError("MCP disconnected")
        ) as open_reader:
            self.assertEqual(self.request("POST", start + "?metrics_backend=other")[0], 422)
            self.assertEqual(self.request("POST", start_with_backend)[0], 503)
            model.decide.assert_not_called()

            code, trace = self.request("GET", trace_path)
            self.assertEqual(code, 200, trace)
            self.assertEqual(trace["status"], "in_progress")
            self.assertEqual(trace["metrics_backend"], "mcp")
            self.assertIsNone(trace["validated_skill_ids"])
            self.assertIsNone(trace["plan_id"])

            open_reader.side_effect = None
            open_reader.return_value = nullcontext(mcp_reader)
            code, response = self.request("POST", trace_path + "/resume")
            self.assertEqual(code, 200, response)
            self.assertEqual(response["plan"]["status"], "pending_approval")
            self.assertEqual(open_reader.call_count, 2)

        code, trace = self.request("GET", trace_path)
        self.assertEqual(code, 200, trace)
        self.assertEqual(trace["metrics_backend"], "mcp")
        self.assertEqual(trace["status"], "completed")
        self.assertEqual(trace["validated_skill_ids"], ["f01"])
        self.assertEqual([result["output"] for result in trace["tool_results"]], [8, True])
        api.metrics_reader.get_pending_tasks.assert_not_called()
        api.metrics_reader.is_consumption_paused.assert_not_called()

    def test_mcp_tool_error_remains_in_trace_without_a_recovery_plan(self):
        incident = self.create_incident()
        start = f"/incidents/{incident}/workflows/backlog-agent"
        model = Mock()
        model.decide.side_effect = [
            self.metric_call("backlog-1", "read_pending_tasks"),
            FinalDiagnosis("MCP metrics are unavailable"),
        ]
        mcp_reader = Mock()
        mcp_reader.get_pending_tasks.side_effect = RuntimeError("MCP tool failed")
        with patch.dict(
            api.app.dependency_overrides, {api.get_backlog_model_client: lambda: model}
        ), patch.object(
            metrics_client, "open_mcp_metrics_reader", return_value=nullcontext(mcp_reader)
        ):
            code, response = self.request("POST", start + "?metrics_backend=mcp")
        self.assertEqual(code, 200, response)
        self.assertIsNone(response["plan"])
        code, trace = self.request("GET", f"{start}/{response['agent_run_id']}")
        self.assertEqual(code, 200, trace)
        self.assertEqual(trace["metrics_backend"], "mcp")
        self.assertEqual(trace["tool_results"][0]["error"]["code"], "tool_failed")
        self.assertIsNone(trace["plan_id"])
        api.metrics_reader.get_pending_tasks.assert_not_called()

    @staticmethod
    def metric_call(call_id, name):
        return ToolCall(
            call_id=call_id,
            name=name,
            arguments={"service": "inventory-worker"},
        )
