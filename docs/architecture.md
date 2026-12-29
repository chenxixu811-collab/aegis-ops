# Aegis Ops — System architecture

范围：本地业务模拟、四类故障、受控恢复；不是生产运维控制平台。

## 1. 总体架构

```mermaid
flowchart TB
    U[运维人员或 API 客户端] --> A[Ops FastAPI]
    subgraph App["Ops Application · apps/ops"]
        A --> R[Router / Dispatcher]
        R --> B["F01 / F03 Worker Agent"]
        R --> P["F02 Pool Agent"]
        R --> M["F04 Coordinator"]
        R --> N[Manual Review]
        B --> V[Evidence Policy]
        P --> V
        M --> V
        V --> Q[Recovery Plan]
        Q --> G[Approval / Executor]
        G --> I[Independent Verification]
        D[(SQLite: incidents / traces / plans / verification / memory)]
        R --> D
        V --> D
        G --> D
        I --> D
    end
    subgraph H["Reusable Harness · harness"]
        L[Agent Runtime]
        T[Read-only Tool Registry]
        C[ModelClient / Checkpoint / Budget]
        S[Skill / Memory Contracts]
        K[Multi-Agent Coordinator / Evidence merge]
        MW[Middleware / Context Budget]
        OB[Runtime Observability]
        L --> T
        L --> C
        L --> MW
        L --> OB
        K --> L
        S --> L
    end
    B --> L
    P --> L
    M --> K
    subgraph Sim["Local Simulation and Evidence Adapters"]
        W[Inventory Worker :8001]
        O[Order API :8002]
        PR[Prometheus :9090]
        W --> PR
        O --> PR
        OB --> PR
        O --> W
        LG[Config History / Logs]
        O --> LG
    end
    T --> PR
    T --> LG
    G --> W
    G --> O
    I --> PR
    I --> LG
```

图表示调用及数据依赖，而非 Python import 图。ToolRegistry 通过 Ops 注册的
handler 读取指标、配置或日志；通用 Harness 不直接依赖这些服务。
MCP 是 Worker 指标读取的可选适配方式，不是所有工具必须经过的层。
Docker sandbox 是可独立使用的执行能力，不表示每个诊断工具均在容器内运行。

| 层 | 路径（相对 src/aegis） | 责任 |
|---|---|---|
| 通用执行 | harness/runtime.py、model_client.py、state.py、deepseek_client.py | 模型协议、迭代决策、工具调用、预算和 checkpoint |
| 工具与扩展 | harness/tools.py、skills.py、memory.py、sandbox/ | 工具注册/作用域、技能与记忆约束、沙箱能力 |
| 编排 | harness/multi_agent/ | 子任务合同、独立循环、协调和证据合并 |
| 业务应用 | apps/ops/api.py、application/、agent/、domain/ | 路由、事故诊断、业务 Policy、恢复和验证 |
| 数据持久化 | apps/ops/repository.py、persistence/ | SQLite，repository 为稳定入口 |
| 业务与观测 | apps/ops/simulation/、adapters/、metrics.py、log_analysis/、mcp_integration/ | 模拟服务、实时指标及日志证据 |
| 评测 | apps/ops/evaluation/、tests/ | 离线回放、对照实验、单元/集成/场景/架构测试 |

## 2. 四类故障

| Skill | 服务 | 故障 | 受控动作 |
|---|---|---|---|
| F01 | inventory-worker | 消费暂停导致积压 | resume_worker |
| F02 | order-api | 连接池保留槽位耗尽 | release_order_pool_reservations |
| F03 | inventory-worker | 处理配置异常导致变慢 | restore_worker_processing_config |
| F04 | order-api | 分发目标配置错误 | rollback_order_config |

这四个技能定义位于 apps/ops/skill_definitions/。F01/F03 共用 Worker Agent。
F04 同时保留单 Agent 入口；统一 Router 选择 Multi-Agent。
健康、信号冲突或不满足观测质量要求的订单服务进入 manual_review，不调度诊断 Agent。

## 3. 统一调查与恢复时序

```mermaid
sequenceDiagram
    actor U as 运维人员
    participant A as Ops API
    participant R as Router / Dispatcher
    participant H as Agent Runtime / Coordinator
    participant P as Policy
    participant D as SQLite
    participant E as Recovery Executor
    participant S as 模拟服务
    U->>A: 创建 Incident / 启动 Investigation
    A->>R: investigate_incident
    R->>D: 保存路由快照
    alt manual_review
        R-->>A: 不派发 Agent
    else eligible route
        R->>H: 选择业务 Agent
        H->>S: 通过注册的只读工具收集证据
        H->>P: 当前证据与模型引用
        P-->>H: 确认或拒绝
        H->>D: 持久化运行结果
        R-->>A: 调查结果
    end
    A->>D: 保存调查最终状态
    U->>A: 请求恢复计划
    A->>D: 检查已完成且已确认的调查与证据来源
    alt 证据有效且满足恢复条件
        A-->>U: pending_approval 计划
        U->>A: approve
        U->>A: execute
        A->>E: 检查审批和执行前置条件
        E->>D: 原子 claim
        E->>S: 受控恢复动作
        E->>D: 记录执行结果
        U->>A: 对应故障 verify
        A->>S: 独立读取恢复后证据
        A->>D: 保存验证历史
        A-->>U: 验证结论
    else 不符合恢复条件
        A-->>U: 拒绝恢复
    end
```

F01/F03 的 backlog workflow 可在调查时创建待审批计划；统一 recovery-plan
接口读取并核验已有计划。F02/F04 根据已确认调查生成计划。
调查结果、计划执行结果、恢复验证是不同的状态，不能互相替代。
执行 claim 保障同一计划不被重复争抢执行；不确定结果进入 execution_unknown，
不能承诺跨系统 exactly-once。部分执行见 reconcile_interrupted_recovery。

## 4. F04 Multi-Agent

```mermaid
flowchart LR
    C[Coordinator] --> M[Metrics Agent]
    M --> X[Metrics outcome]
    C --> H[Change Agent]
    H --> Y[Change outcome]
    X --> E[Evidence merge]
    Y --> E
    E --> P[Deterministic F04 Policy]
    P --> D[Verified diagnosis or rejection]
```

- Metrics Agent：read_order_config_metrics、read_connection_pool。
- Change Agent：read_order_config_history、analyze_service_logs。
- 每个角色 3 次模型决策和 2 次工具预算；协调层合计 6/4。
- 默认顺序运行，`AEGIS_F04_EXECUTION_MODE=parallel` 可启用两个 worker 并行。一个角色异常时可保留另一角色证据，但证据不完整不得确认。线程内阻塞调用不能强制中止，截止时间用于拒绝超时结果。
- 历史恢复记忆通过 memory_service 注入，只供参考，不是当前证据或动作授权。
- 角色权限、调用标识、所属事故、证据完整性以及业务一致性均由代码约束。

实验：合成局部异常回放未受影响证据收集率 50% vs 100%。真实模型对照显示并行延迟优势，同时通过率存在取舍。
详情和限制见 [评测报告](evaluation.md)。

## 5. 安全与已知范围

模型只拥有注册的只读诊断工具；恢复动作走应用层审批与确定性执行，不是模型任意命令。
本地模拟 API 不等于生产认证授权系统；禁止公开暴露测试故障注入端点。
独立验证依赖新指标/日志窗口，HTTP 执行成功不等于业务恢复。
没有承诺通用 token 摘要压缩、分布式 Agent 调度或生产级 RBAC。

## 6. 通用 Harness 能力

- `harness/middleware.py`：受限请求转换与生命周期观察，不允许重写当前证据或扩大权限。
- `harness/context.py`：以 JSON UTF-8 字节估算上下文，优先保留必需证据，超预算拒绝；不是精确 tokenizer 或生成式摘要。
- `harness/observability.py`：按 Runtime 循环与子角色记录模型/工具调用、耗时、SDK 返回的实际 Token，`GET /observability/runs` 查询进程内最近记录，`GET /metrics` 提供 Prometheus 指标。不会触发新的诊断或恢复。
- 进程内遥测重启清空，SQLite 业务轨迹仍是持久审计来源；不声称已有分布式追踪、完整计费统计或强制终止阻塞调用。
