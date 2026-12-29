# Harness design

通用 Harness 与业务应用隔离。下列模块负责执行机制，具体业务证据、服务范围与恢复授权由应用层注入。

| 能力 | 实现 | 语义与约束 |
|---|---|---|
| Runtime | `src/aegis/harness/runtime.py` | 受预算限制的模型/工具循环，结构化诊断与检查点；不执行任意写操作 |
| Tools & Skills | `harness/tools.py`、`harness/skills.py` | 注册工具、结构化参数验证、技能所需工具与服务范围 |
| Middleware | `harness/middleware.py` | 受限请求转换与生命周期观察，保护当前证据与模型权限；只允许去掉有序可选历史记忆 |
| Context | `harness/context.py` | UTF-8 JSON 字节量估算预算，优先保留必需证据，超预算拒绝；不是 provider tokenizer |
| Memory | `harness/memory.py` | 可选历史案例契约，不授予当前诊断或动作权限 |
| Multi-Agent | `harness/multi_agent/` | 固定角色上下文与工具范围、顺序/并行、独立子结果与证据合并 |
| Observability | `harness/observability.py` | 按循环与角色记录模型/工具耗时、SDK 使用量，进程内近期报告与 Prometheus |
| Sandbox | `harness/sandbox/` | 独立隔离执行能力，不表示所有业务工具都在容器中运行 |

## Runtime 生命周期

```mermaid
flowchart LR
    C[ModelRequest / Checkpoint] --> B[Budget / Middleware]
    B --> M[Model decision]
    M -->|allowed tool| T[Tool Registry]
    T --> R[ToolResult and checkpoint]
    R --> B
    M -->|final diagnosis| D[Business policy]
    B -->|budget exceeded| S[Safe stop]
    M -->|invalid / failed| S
```

业务 Policy 只接受真实成功工具结果，诊断摘要与引用证据由代码校验，拒绝引用不可用证据或扩大动作权限。

## F04 多角色编排

Metrics Agent 读取配置指标和连接池，Change Agent 读取配置历史和日志。每个角色最多 3 次模型决策、2 次工具调用，合计 6/4。默认顺序执行，配置 `AEGIS_F04_EXECUTION_MODE=parallel` 时以有界线程并行；角色失败时可保留另一个角色的证据，但必要证据缺失仍拒绝故障确认。截止时间拒绝迟到结果，不承诺强取消阻塞 I/O。

## 上下文与观测

`AEGIS_CONTEXT_TOKEN_BUDGET` 默认 65536，为保守估算上限，并非模型官方上下文窗口或计费 Token。历史案例只有在空间允许时注入，需保留完整的当前必需证据。没有生成式摘要替代当前证据。

各 Runtime 循环通过 ContextVar 管理独立遥测，包括并行角色：记录模型/工具生命周期、SDK 返回的 prompt/completion/total usage、缺失 usage、上下文投影以及拒绝。最多保留近期 100 个循环，重启清空；事故 ID 用于查询记录，不作为高基数 Prometheus 标签。服务 API 提供 `/observability/runs` 和 `/metrics`，查询本身不触发模型调用。

业务恢复的审批、计划状态、证据验证和 SQLite 轨迹独立于上述 Harness 运行遥测。详见 [系统架构](architecture.md) 和 [实验评估](evaluation.md)。
