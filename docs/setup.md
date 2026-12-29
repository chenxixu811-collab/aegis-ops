# Local setup and operations

## 环境与依赖

已验证 Windows、Python 3.14.6、Prometheus 3.16.0。`requirements.txt` 固定直接依赖，`requirements.lock.txt` 保存完整 Windows 依赖快照。其他平台需重新解析适用依赖，不能将该快照视为跨平台保证。

在仓库根目录执行：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock.txt
.\.venv\Scripts\python.exe -m pip check
$env:PYTHONPATH = (Resolve-Path .\src).Path
```

## 离线复现与测试

```powershell
.\scripts\run_offline_demo.ps1
.\.venv\Scripts\python.exe -B -m unittest discover `
    -s src/aegis/apps/ops/tests -p 'test_*.py' -q
```

无需外部 LLM、Worker 或 Prometheus。离线报告使用合成证据；首次安装依赖可能需要网络。测试临时数据库与本地业务数据库隔离。

## 本地服务

在四个 PowerShell 窗口中使用仓库根目录。三个 Python 服务窗口先设置 `PYTHONPATH`：

```powershell
$env:PYTHONPATH = (Resolve-Path .\src).Path
```

| 服务 | 启动命令 |
|---|---|
| Worker | `.\.venv\Scripts\python.exe -m uvicorn aegis.apps.ops.simulation.inventory_worker:app --host 127.0.0.1 --port 8001` |
| Order API | `.\.venv\Scripts\python.exe -m uvicorn aegis.apps.ops.simulation.order_api:app --host 127.0.0.1 --port 8002` |
| Prometheus | `prometheus.exe --config.file=prometheus.yml --web.listen-address=127.0.0.1:9090 --storage.tsdb.path=./data/prometheus` |
| Ops API | `.\.venv\Scripts\python.exe -m uvicorn aegis.apps.ops.api:app --host 127.0.0.1 --port 8000` |

Prometheus 可执行文件须已安装在 PATH 中。访问 `/targets` 检查三个项目服务抓取是否正常。

如需真实模型调查，复制 `.env.example` 为 `.env`（不要覆盖已有配置），填写授权的 DeepSeek API 地址、模型和密钥，并在 Ops API 启动命令后添加 `--env-file .env`。不要提交 `.env`。真实调用会产生服务端用量；纯规则基线和离线演示无需配置凭证。

## F01 本地恢复示例

打开 Worker Swagger `http://127.0.0.1:8001/docs` 和 Ops Swagger `http://127.0.0.1:8000/docs`。仅在隔离的测试环境操作。

1. Worker 调用 `POST /worker/pause`，再通过 `POST /tasks` 入队。等待 Prometheus 显示 Worker 暂停及积压。
2. Ops 调用 `POST /incidents`，请求体 `{"affected_service":"inventory-worker","summary":"Worker paused with tasks queued"}`，保存 incident_id。
3. 调用 `POST /incidents/{incident_id}/workflows/backlog-agent`（真实模型）或 `/workflows/backlog`（规则基线）。只有证据满足策略才创建待审批计划。
4. 回查调查轨迹，确认 tool_calls、tool_results 与 evidence_call_ids。
5. 由授权人员调用 `POST /recovery-plans/{plan_id}/approve`，再调用 `/execute`。等新指标后调用 `/verify`。
6. 若结果为 `draining`，正常处理任务后再次独立验证。验证成功才标记 `recovered`。

统一调查及 F02/F04 恢复接口见 [API 参考](api_reference.md)。

## 运行状态与指标

```powershell
Invoke-RestMethod 'http://127.0.0.1:8000/observability/runs?limit=10' |
    ConvertTo-Json -Depth 8
(Invoke-WebRequest -UseBasicParsing 'http://127.0.0.1:8000/metrics').Content
```

近期记录是进程内有界缓存，重启后为空属于正常现象。真实模型用量仅在同一个运行进程取得 SDK usage 后出现。业务调查及计划历史持久化于本地 SQLite。

## 故障实验

`run_offline_demo.ps1` 不修改业务状态。`accept_f02_recovery.ps1`、`accept_f04_recovery.ps1`、`accept_routed_recovery.ps1` 等现场脚本会注入本地模拟故障，并可能创建订单、调用付费模型、在人工输入 APPROVE 后执行模拟恢复。仅在隔离、空闲、健康的本地模拟环境使用，遵守脚本前置校验和证据时效要求。禁止指向生产系统或绕过审批。
