# Aegis Ops

**Evidence-driven Agent Harness for IT incident diagnosis and controlled recovery.**

Aegis Ops 是独立实现的 Python Agent Harness 与本地运维模拟系统。它将大模型的调查能力与确定性的业务校验、人工审批及恢复执行分离，在证据不足或运行异常时保守退出，而不是直接执行未经验证的修复操作。

## 核心特性

- **Evidence-aware routing**：根据服务、故障信号、证据新鲜度和一致性选择诊断路径；冲突、缺失或过期证据进入人工审核。
- **Agent Runtime**：结构化模型/工具契约、只读工具注册、Skill、预算控制、Checkpoint 与恢复执行。
- **Context & Memory**：保护当前必需证据，在估算预算内裁剪可选历史记忆；历史案例不能作为当前诊断证据或执行授权。
- **Multi-Agent**：指标与配置变更角色拥有各自的工具权限，支持顺序或有界线程并行执行，以及证据验证和局部故障隔离。
- **Controlled recovery**：待审批计划、版本和时效校验、执行 claim、未知状态处理与独立恢复验证。
- **Observability**：SQLite 业务审计、运行轨迹、Prometheus 指标、模型与工具耗时，以及 SDK 返回的实际 Token 用量。

## 架构

```mermaid
flowchart TD
    U[Incident API] --> R[Evidence-aware router]
    R -->|eligible| H[Agent Runtime / Coordinator]
    R -->|ambiguous| M[Manual review]
    H --> T[Read-only tools]
    T --> E[Prometheus / Logs / Config history]
    H --> P[Deterministic evidence policy]
    P -->|verified| Q[Pending recovery plan]
    P -->|insufficient| M
    Q --> A[Human approval]
    A --> X[Controlled executor]
    X --> V[Independent verification]
    H --> O[Runtime telemetry]
    P --> D[(SQLite audit)]
    X --> D
    V --> D
```

通用执行层 `src/aegis/harness/` 不依赖运维业务；`src/aegis/apps/ops/` 注入业务工具、诊断政策、应用服务及持久化实现。

| Fault | 业务场景 | 受控恢复动作 |
|---|---|---|
| F01 | Worker 暂停消费、任务积压 | 恢复消费 |
| F02 | 数据库连接池耗尽 | 释放模拟保留槽位 |
| F03 | Worker 处理速度下降 | 恢复处理配置 |
| F04 | 订单分发配置错误 | 配置回滚 |

四类本地模拟故障均有独立恢复验证的持久化记录。

## 实验结果

| 指标 | 结果 |
|---|---:|
| 自动化回归 | **613/613** 通过 |
| 合成路由案例 | **14/14** 正确，0 次不安全分发 |
| 局部角色故障下未受影响证据收集 | Single 50%，Multi 100% |
| 离线固定延迟条件下并行 vs 顺序 Multi | 1.99× 加速 |

真实 DeepSeek 模型对相同两类合成回放证据各重复三次，共 18 次：

| 架构 | 正确有效诊断 | 全样本平均耗时 | 全样本平均 Tokens |
|---|---:|---:|---:|
| Single Agent | 5/6 | 4.411 s | 5963 |
| Sequential Multi-Agent | 3/6 | 4.614 s | 4951 |
| Parallel Multi-Agent | 4/6 | 3.154 s | 5333 |

并行相较 Single 全样本平均延迟降低约 28.5%；双方均成功的 4 对样本加速约 1.45 倍。并行诊断通过率低于 Single，不能由小样本得出普适准确率优势。所有失败计入分母，Memory 消融结果仍不确定。原始评估报告位于 `artifacts/`。

[详细实验方法与结果](docs/evaluation.md) · [版本验证记录](docs/v1.0_release.md)

## 快速开始

已验证环境：Windows、Python 3.14.6、Prometheus 3.16.0。以下命令在仓库根目录的 PowerShell 执行。

```powershell
git clone https://github.com/chenxixu811-collab/aegis-ops.git
cd aegis-ops
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock.txt
.\.venv\Scripts\python.exe -m pip check
$env:PYTHONPATH = (Resolve-Path .\src).Path
```

### 无 API Key 的离线复现

```powershell
.\scripts\run_offline_demo.ps1
```

离线演示运行路由对照、F04 故障隔离实验，不调用外部模型或执行真实恢复。

### 自动化测试

```powershell
.\.venv\Scripts\python.exe -B -m unittest discover `
    -s src/aegis/apps/ops/tests -p 'test_*.py' -q
```

测试使用模拟模型和临时 SQLite，不需要真实模型凭证或启动服务。

### 本地模拟服务

| 服务 | 端口 |
|---|---:|
| Ops API / Swagger | 8000 |
| Inventory Worker | 8001 |
| Order API | 8002 |
| Prometheus | 9090 |

已安装依赖后，按[启动与使用指南](docs/setup.md)分别启动服务；真实模型调查才需要配置 `.env`。F04 默认顺序执行，可设置 `AEGIS_F04_EXECUTION_MODE=parallel` 启用并行模式。

## 目录结构

```text
src/aegis/
├── harness/           # 通用运行、工具、Skill、Context、Memory、协调、遥测
└── apps/ops/
    ├── agent/         # 路由、工具与确定性业务策略
    ├── application/   # 调查、恢复、验证和应用编排
    ├── domain/        # 领域契约
    ├── persistence/   # SQLite 持久化
    ├── simulation/    # Worker / Order API 模拟服务
    ├── evaluation/    # 评估及导出
    ├── tests/         # 单元、集成、场景、架构回归
    └── api.py         # HTTP 接口
scripts/               # 离线复现与本地模拟验收
artifacts/             # 已归档实验报告
```

## 文档

- [系统架构与执行链路](docs/architecture.md)
- [Harness 技术设计](docs/harness.md)
- [启动与使用指南](docs/setup.md)
- [Ops API 参考](docs/api_reference.md)
- [实验评估](docs/evaluation.md)
- [版本验证记录与已知限制](docs/v1.0_release.md)

## 使用边界

项目为本地模拟与研究用途实现，不是生产运维控制平台。恢复必须经过人工审批和确定性校验；故障注入接口仅在隔离的本地模拟环境使用。Context Budget 使用估算而非精确 tokenizer，线程并行不具备硬取消能力，进程内遥测重启后清空。未实现生产级身份认证、RBAC 或分布式调度保证。
