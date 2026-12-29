# Ops API reference

Base URL: http://127.0.0.1:8000；运行服务后访问 /docs 或 /openapi.json 查看完整请求响应 schema。
以下是从 api.py 的路由声明静态提取的接口清单，不启动服务、不触发操作。

## 1. 推荐业务流程

1. POST /incidents：请求体包含 affected_service、summary，取得 incident_id。
2. POST /incidents/{incident_id}/investigations：证据感知路由，取得 investigation_id。
3. GET /incidents/{incident_id}/investigations/{investigation_id}：回放已存调查，不再次调用模型。
4. POST /incidents/{incident_id}/investigations/{investigation_id}/recovery-plan：仅接受已完成且确认的调查；Worker 读取已有计划，订单类生成对应计划。
5. POST /recovery-plans/{plan_id}/approve：批准待执行计划。
6. POST /recovery-plans/{plan_id}/execute：执行审批后的计划；执行不确定与错误分别处理。
7. 对 F01/F03 使用 /verify，F02 使用 /verify-order，F04 使用 /verify-order-config。
8. GET /incidents/{incident_id}/overview 与各 trace、verification、run 接口用于审计。

审批与执行是两次明确的操作，不是模型工具。未确认、未审批或不符合执行前置条件应拒绝。
典型异常：404 资源不存在、409 状态或证据条件不满足、502 执行结果不确定。
具体状态码与参数以 OpenAPI 和对应 handler 为准。

## 2. 当前 Ops API 路由清单

| Method | Path | Handler (api.py) |
|---|---|---|
| GET | `/metrics` | `read_harness_metrics` |
| GET | `/observability/runs` | `read_runtime_observations` |
| POST | `/incidents` | `register_incident` |
| POST | `/incidents/{incident_id}/workflows/backlog` | `start_backlog_workflow` |
| POST | `/incidents/{incident_id}/workflows/backlog-agent` | `start_backlog_agent` |
| POST | `/incidents/{incident_id}/workflows/backlog-agent/{agent_run_id}/resume` | `resume_backlog_agent_route` |
| GET | `/incidents/{incident_id}/workflows/backlog-agent/{agent_run_id}` | `read_backlog_agent_trace` |
| GET | `/incidents/{incident_id}` | `read_incident` |
| POST | `/incidents/{incident_id}/evidence/backlog` | `read_backlog_evidence` |
| GET | `/incidents/{incident_id}/evidence` | `read_incident_evidence` |
| GET | `/incidents/{incident_id}/diagnosis/backlog` | `read_backlog_diagnosis` |
| POST | `/incidents/{incident_id}/recovery-plans/backlog` | `create_backlog_recovery_plan` |
| POST | `/recovery-plans/{plan_id}/approve` | `approve_plan` |
| POST | `/recovery-plans/{plan_id}/execute` | `execute_plan` |
| POST | `/recovery-plans/{plan_id}/verify` | `verify_plan` |
| GET | `/runs/{run_id}` | `read_run` |
| GET | `/recovery-plans/{plan_id}/run` | `read_recovery_run` |
| GET | `/incidents/{incident_id}/overview` | `read_incident_overview` |
| GET | `/workflows/backlog/{workflow_run_id}` | `read_backlog_workflow_progress` |
| POST | `/incidents/{incident_id}/workflows/order-agent` | `start_order_agent` |
| GET | `/incidents/{incident_id}/workflows/order-agent/{agent_run_id}` | `read_order_agent_trace` |
| POST | `/incidents/{incident_id}/workflows/order-agent/{agent_run_id}/recovery-plan` | `create_order_recovery_plan` |
| POST | `/recovery-plans/{plan_id}/verify-order` | `verify_order_plan` |
| GET | `/recovery-plans/{plan_id}/order-verifications` | `read_order_verifications` |
| POST | `/incidents/{incident_id}/workflows/order-config-agent` | `start_order_config_agent` |
| GET | `/incidents/{incident_id}/workflows/order-config-agent/{agent_run_id}` | `read_order_config_agent_trace` |
| POST | `/incidents/{incident_id}/workflows/order-config-agent/{agent_run_id}/recovery-plan` | `create_order_config_recovery_plan` |
| POST | `/recovery-plans/{plan_id}/verify-order-config` | `verify_order_config_plan` |
| GET | `/recovery-plans/{plan_id}/order-config-verifications` | `read_order_config_verifications` |
| POST | `/incidents/{incident_id}/workflows/order-config-multi-agent` | `start_f04_multi_agent` |
| GET | `/incidents/{incident_id}/workflows/order-config-multi-agent/{coordinator_run_id}` | `read_f04_multi_agent_trace` |
| POST | `/incidents/{incident_id}/workflows/order-config-multi-agent/{coordinator_run_id}/recovery-plan` | `create_order_config_multi_agent_recovery_plan` |
| POST | `/incidents/{incident_id}/investigations` | `start_routed_investigation` |
| GET | `/incidents/{incident_id}/investigations/{investigation_id}` | `read_routed_investigation` |
| POST | `/incidents/{incident_id}/investigations/{investigation_id}/recovery-plan` | `create_routed_recovery_plan` |

## 3. 使用边界

- 兼容的单 Agent、Worker 固定规则路径仍可用于对照；新演示推荐统一 investigations。
- 查询接口不等于重新调查；执行成功也不等于恢复验证成功。
- 本地模拟服务 8001/8002 的故障注入接口不列为 Ops 正式对外接口。
- 不对公网暴露模拟控制接口；该系统没有生产级身份认证或多租户授权承诺。

两个只读运行观测接口：/metrics 不出现在 Swagger 中，提供 Prometheus exposition 数据；/observability/runs?limit=20 返回进程内最近循环段。
